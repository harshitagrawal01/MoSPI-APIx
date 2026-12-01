# MoSPI-APIx (Cloud & DevSecOps Layer)

[![CI/CD Pipeline](https://github.com/harshitagrawal01/MoSPI-APIx/actions/workflows/ci_pipeline.yml/badge.svg)](https://github.com/harshitagrawal01/MoSPI-APIx/actions/workflows/ci_pipeline.yml)

This repo holds the AWS infrastructure, container setup, orchestration, and security tooling I built for our 6-member **Smart India Hackathon 2026** team project (`MoSPI-APIx` — a daily airfare price-index ingestion pipeline).

**My role:** I owned the full compute, containerization, residential egress networking, Step Functions orchestration, AST patch validator, and CI/CD pipeline (`infra-compute/`, `scraper-code/Dockerfile`, `master_worker.py`, `patch_validator.py`, `test_guards.py`, and `.github/workflows/ci_pipeline.yml`). A teammate set up the base VPC and IAM layer (`infra/core/`), and the rest of the team wrote the site-specific scrapers and the index dashboard.

> **Scope note:** The team's site-specific DOM scrapers and scraped CSVs are not in this public repo. AWS account IDs, emails, and device IPs are replaced with placeholders (`123456789012`, `100.64.0.10–12`), and you can run the unit tests, AST exploit check, and Lambda allocator locally in 30 seconds below.

---

## How it works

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

    subgraph SelfHeal["LLM Self-Healing & AST Validation"]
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

## Problems I ran into and how I solved them

### 1. Skipping the `$33/month` NAT Gateway (`infra/core/` & `infra-compute/`)
In my previous AWS project (`MediConnect`), an idle NAT Gateway and EKS control plane burned through my credits fast. For this batch pipeline, I ran Fargate Spot tasks (`4:1` Spot-to-On-Demand) inside public subnets locked down with a zero-inbound security group (`ingress = []`), and routed S3 traffic over a free S3 Gateway VPC Endpoint. If AWS reclaims a Spot task mid-run, `master_worker.py` catches `SIGTERM` inside the 120-second `stopTimeout` window and flushes partial CSVs and logs to S3. Terraform state is split into `core/terraform.tfstate` and `compute/terraform.tfstate` so two people can apply independently without lock conflicts.

### 2. Why Tailscale had to run as a userspace SOCKS5 sidecar (`fargate.tf` & `master_worker.py`)
We only fetch publicly visible fare quotes at a low, fixed rate (30 searches per portal per day with pauses between routes), but Indian travel portals routinely time out or return empty pages to AWS datacenter IPs. Routing those jobs through three team members' 5G Android phones over Tailscale fixed that without paying for proxy vendors. This was built as a hackathon prototype; before any production deployment, I would review each portal's Terms of Service and `robots.txt`.

**What broke on Fargate:** Normal WireGuard/Tailscale needs `CAP_NET_ADMIN` and `/dev/net/tun`, which AWS Fargate blocks. The fix was running `tailscale-sidecar` in userspace mode (`--tun=userspace-networking --socks5-server=localhost:1055`) in the same task namespace, with `scraper-container` waiting on `dependsOn: HEALTHY` and `nc -z 127.0.0.1 1055`.

**Fail-closed check & cold-boot bug:** Before touching any portal, `master_worker.py` opens Chrome through `socks5://127.0.0.1:1055` and checks `https://ipinfo.io/json`. If the exit ASN is still a cloud datacenter (`Amazon`, `AWS`, `Google`, etc.), it aborts. In our first 3-phone run, one phone took 4 seconds to wake up its tunnel, so Attempt 1 saw the AWS IP and aborted immediately. I changed it to retry up to 5 times (5 seconds apart) before aborting.

### 3. Step Functions orchestration and fault isolation (`orchestration.tf` & `lambda_helper.py`)
`lambda_helper.py` reads `PHONE_IPS`, sets `max_concurrency = len(phone_ips)`, and assigns the 6 portals round-robin across the phones. Each `ecs:runTask.sync` call sits inside a `Catch` block with `ResultPath = "$.task_result"` so one failing portal never stops the other five.

**Timezone bug we caught live:** At 1:40 AM IST, the audit Lambda flagged all 6 CSVs as missing because the Lambda used IST (`2026-11-25`) while the container uploaded under UTC (`2026-11-24`). Switching `master_worker.py` to IST and adding `<HH-MM-SS>` timestamps to filenames fixed both the mismatch and prevented repeated manual runs from overwriting earlier files.

### 4. Validating AI-generated DOM patches (`patch_validator.py` & `master_worker.py`)
When a site changes its HTML, the self-healer asks an LLM for a small patch. Running LLM output inside an AWS container is risky, so I put three guardrails around it:
- **AST allowlist (`common/patch_validator.py`):** Diffs `ast.dump()` against the baseline file and rejects new imports, altered `open()` arguments, `__import__`, `eval`/`exec`, `subprocess`, or `os.environ` access.
- **Baked SHA-256 hashes (`Dockerfile`):** Build time writes `/app/baked_hashes.json` so stale S3 patches from older images are ignored on boot.
- **Stripped IAM credentials (`master_worker.py`):** Strips `AWS_CONTAINER_CREDENTIALS_RELATIVE_URI` before spawning the child scraper, and the task role explicitly denies writes to `*/status.json`.

### 5. 4-Job GitHub Actions CI/CD & Keyless OIDC (`.github/workflows/ci_pipeline.yml` & `infra-compute/github_oidc.tf`)
- **Job 1:** Secret/bloat scan, 8 unit tests, and core AST check.
- **Job 2:** Offline `terraform validate` for `infra/core` and `infra-compute`.
- **Job 3:** Manual-dispatch Docker Buildx build, in-container smoke test (`google-chrome`, `xvfb-run`, `xauth`, `baked_hashes.json`), and keyless OIDC push to ECR.
- **Job 4:** Writes `status=rejected` to S3 `status.json` whenever a reviewer closes an unmerged `auto-heal/*` PR so rejected patches never load on boot.

---

## Verify it locally in 30 seconds (no AWS account needed)

```bash
git clone https://github.com/harshitagrawal01/MoSPI-APIx.git
cd MoSPI-APIx
```

1. **Run the 8 unit tests (fare accounting checks + AST security allowlist):**
   ```bash
   python3 scraper-code/tests/test_guards.py
   ```
2. **Run the AST exploit & 3-phone Lambda allocator demo (Windows, macOS, Linux):**
   ```bash
   python3 scripts/demo_verify.py
   ```
3. **Validate Terraform offline (requires Terraform CLI):**
   ```bash
   (cd infra/core && terraform init -backend=false && terraform validate)
   (cd infra-compute && terraform init -backend=false && terraform validate)
   ```

---

## Live AWS execution screenshots (`ap-south-1`, IDs redacted)

**Step Functions** — full succeeded run (`AllocatePhones` -> `RunAllOTAs` -> `AuditS3AndAlert`):
![AWS Step Functions Graph](docs/screenshots/01-step-functions-graph.png)

**Tailscale** — 3 Android 5G exit nodes online:
![Tailscale 3-Phone 5G Mesh](docs/screenshots/02-tailscale-5g-mesh.png)

**CloudWatch (boot)** — port `1055` up, Chrome verified on Reliance Jio (`Country=IN`), starting 30 routes:
![CloudWatch 5G Verified](docs/screenshots/03-cloudwatch-5g-verified.jpg)

**CloudWatch (finish)** — exit code `0` and CSV/log uploaded to S3:
![CloudWatch S3 Flush](docs/screenshots/04-cloudwatch-s3-flush.jpg)

**S3 Data Lake** — separated into `processed/`, `logs/`, and `backup/`:
![S3 Data Lake Root](docs/screenshots/05-s3-data-lake-root.jpg)

**S3 Outputs** — 30-route CSVs landed under `processed/2026-11-27/`:
![S3 Processed 30-Route CSVs](docs/screenshots/06-s3-processed-30routes.jpg)

**GitHub Actions** — secret gate, unit tests, AST audit, and Terraform validation passing in 31s:
![GitHub Actions CI/CD Green](docs/screenshots/07-github-actions-green.png)

---

## Repo layout

```text
MoSPI-APIx/
├── .github/workflows/ci_pipeline.yml  # 4-Job CI/CD pipeline
├── infra/core/                        # Layer 1 Terraform: VPC, Zero-Inbound SG, S3 Endpoint, ECR, IAM
├── infra-compute/                     # Layer 2 Terraform: Fargate Spot, Sidecar, Step Functions, OIDC, Lambda
├── scraper-code/                      # Dockerfile, master_worker.py, AST guard, rules judge, 8 unit tests
├── scripts/demo_verify.py             # Local AST exploit + 3-phone Lambda allocator demo
└── docs/screenshots/                  # Redacted AWS, Tailscale, and GitHub Actions screenshots
```
