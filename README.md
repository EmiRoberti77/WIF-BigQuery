# AWS → GCP Workload Identity Federation: keyless BigQuery access from EC2

A Python application running on an AWS EC2 instance queries a Google BigQuery table **without any Google service account key**. The application proves who it is with its AWS IAM role, exchanges that proof for short-lived Google tokens, and uses them to run the query.

| Item | Value |
|---|---|
| AWS account | `111122223333` |
| AWS region | `us-east-1` (N. Virginia) |
| EC2 instance | `gcp-wif-test`, Amazon Linux 2023, `t3.micro`, IMDSv2 required |
| AWS IAM role | `gcp-bigquery-wif-role` (no AWS permission policies attached) |
| GCP project | `your-project-id` (project number `123456789012`) |
| Workload identity pool / provider | `aws-wif-pool` / `aws-provider` |
| Service account | `bigquery-wif-sa@your-project-id.iam.gserviceaccount.com` |
| BigQuery data | `your-project-id.wif_lab.customers` (EU multi-region) |

> **The account and project values in this README are placeholders** (`111122223333`, `your-project-id`, `123456789012`, `my-key-pair`). Copy [`.env.example`](.env.example) to `.env`, fill in your real values, and load them with `set -a; source .env; set +a`. `.env` is git-ignored.

**Status:** working. On 2026-11-26 the EC2 app authenticated by federation and returned all three rows from `wif_lab.customers`. The negative security tests in [Section 9](#9-security-verification) have not been run yet.

---

## Contents

1. [Why do this? The security case](#1-why-do-this-the-security-case)
2. [How it works](#2-how-it-works)
3. [Trust and permission boundaries](#3-trust-and-permission-boundaries)
4. [Repository layout](#4-repository-layout)
5. [AWS side setup](#5-aws-side-setup)
6. [GCP side setup](#6-gcp-side-setup)
7. [Connect the two: credential configuration](#7-connect-the-two-credential-configuration)
8. [Run the application on EC2](#8-run-the-application-on-ec2)
9. [Security verification](#9-security-verification)
10. [Logging and auditing](#10-logging-and-auditing)
11. [Network requirements](#11-network-requirements)
12. [Troubleshooting](#12-troubleshooting)
13. [Production hardening](#13-production-hardening)
14. [Cleanup](#14-cleanup)
15. [References](#15-references)

---

## 1. Why do this? The security case

### The problem: service account keys

The traditional way for a workload outside Google Cloud to call a Google API is to download a **service account JSON key** and ship it with the application. That key is a long-lived bearer secret:

- **It doesn't expire.** A user-managed key is valid until someone deletes it, which is often never.
- **Anyone who holds it is the service account.** It works from any machine on the internet, and nothing ties it to the workload it was issued for.
- **It leaks easily.** Keys end up in git repositories, container images, CI logs, backups, laptops and chat messages.
- **It needs a rotation process,** which in practice is often skipped.
- **Attribution is weak.** Audit logs show the service account but can't tell you which machine or workload used the key.

### The solution: federate an identity the workload already has

An EC2 instance already has a strong, automatically rotated identity: its **IAM role**, delivered through the instance metadata service. Workload Identity Federation (WIF) lets Google Cloud **trust AWS to vouch for that identity**, so no Google secret has to exist at all.

| Concern | Service account key | Workload Identity Federation |
|---|---|---|
| Long-lived secret on the workload | Yes, a private key | **None** |
| Credential lifetime | Unlimited until deleted | **About 1 hour** (Google tokens), a few hours (AWS role credentials) |
| Rotation | Manual | **Automatic** (AWS rotates role credentials; the Google library refreshes tokens) |
| Usable from anywhere if stolen | Yes | **No.** The config file is useless without that AWS role's credentials |
| Restricted to a specific workload | No | **Yes**, through the attribute condition (account + role) |
| Audit attribution | Service account only | **AWS role ARN + instance ID** recorded in the STS / IAM Credentials logs |
| Secret distribution problem | Yes | **No.** `wif-config.json` contains no secret |

### What's on the instance, and what's not

```mermaid
flowchart LR
  subgraph EC2["EC2 instance: gcp-wif-test"]
    CFG["wif-config.json<br/>(not a secret: endpoints,<br/>audience, SA email)"]
    APP["Python app"]
    MEM["In-memory tokens only<br/>(expire in about 1 h)"]
  end
  NOKEY["No service account key<br/>No AWS access keys<br/>No passwords"]:::none
  CFG --> APP --> MEM
  classDef none fill:#e8f5e9,stroke:#2e7d32,color:#1b5e20
```

> **Caveat:** with WIF, *the instance itself is the credential*. Anything that can run code on the instance, or reach its metadata service, can obtain tokens. Requiring IMDSv2, restricting SSH, and granting the service account least privilege are what contain that risk (see [Section 13](#13-production-hardening)).

---

## 2. How it works

### Architecture

```mermaid
flowchart LR
  subgraph AWS["AWS account 111122223333 (us-east-1)"]
    APP["EC2 Python app<br/>gcp-wif-test"]
    IMDS["IMDSv2<br/>169.254.169.254"]
    ROLE["IAM role<br/>gcp-bigquery-wif-role"]
    ASTS["AWS STS"]
    ROLE -.attached via instance profile.-> IMDS
    IMDS -->|"temporary AWS credentials"| APP
  end
  subgraph GCP["GCP project your-project-id"]
    GSTS["Google STS<br/>WIF pool: aws-wif-pool<br/>provider: aws-provider"]
    IAMC["IAM Credentials API"]
    SA["Service account<br/>bigquery-wif-sa"]
    BQ["BigQuery<br/>wif_lab.customers (EU)"]
    IAMC --- SA
  end
  APP -->|"1. signed GetCallerIdentity request"| GSTS
  GSTS -->|"2. verify signature"| ASTS
  GSTS -->|"3. federated token"| APP
  APP -->|"4. generateAccessToken"| IAMC
  IAMC -->|"5. SA access token"| APP
  APP -->|"6. SQL query + bearer token"| BQ
```

The application drives every step itself: each API returns a token *to the application*, and no API forwards the request on its behalf. All of this is handled transparently by `google-auth` when `GOOGLE_APPLICATION_CREDENTIALS` points at `wif-config.json`.

### Authentication sequence in detail

```mermaid
sequenceDiagram
  autonumber
  participant A as Python app (google-auth)
  participant M as EC2 IMDSv2
  participant S as Google STS
  participant W as AWS STS
  participant I as IAM Credentials API
  participant B as BigQuery

  A->>M: PUT /latest/api/token (IMDSv2 session token)
  M-->>A: session token
  A->>M: GET region + role credentials
  M-->>A: AccessKeyId, SecretAccessKey, SessionToken (temporary)
  Note over A: Builds and SigV4-signs a<br/>GetCallerIdentity request.<br/>It is NOT sent to AWS by the app.
  A->>S: token exchange (subject_token = signed request)
  S->>W: replays the signed GetCallerIdentity
  W-->>S: arn:aws:sts::111122223333:assumed-role/gcp-bigquery-wif-role/i-...
  Note over S: Maps attributes, evaluates condition:<br/>account == 111122223333 AND<br/>role == gcp-bigquery-wif-role
  S-->>A: federated access token (about 1 h)
  A->>I: generateAccessToken for bigquery-wif-sa
  Note over I: Checks roles/iam.workloadIdentityUser<br/>for the principalSet of that AWS role
  I-->>A: service account OAuth token (1 h)
  A->>B: jobs.insert (SQL) with Bearer token
  Note over B: Checks bigquery.jobUser (project)<br/>and bigquery.dataViewer (dataset)
  B-->>A: rows
```

**Why the signed request is safe to send to Google:** a SigV4 signature proves possession of the AWS credentials without revealing them, and the signed request is scoped to a single `GetCallerIdentity` call that expires within minutes. Google can't use it to do anything in your AWS account.

### Token lifetimes

```mermaid
flowchart LR
  A["AWS role credentials<br/>from IMDS<br/>rotated automatically,<br/>valid for hours"] --> B["Google federated token<br/>about 1 hour"] --> C["Service account token<br/>1 hour (default)"] --> D["BigQuery calls"]
  R["google-auth refreshes<br/>automatically before expiry"] -.-> B
  R -.-> C
```

---

## 3. Trust and permission boundaries

Three independent controls must all pass. Each one is a separate place where access can be revoked.

```mermaid
flowchart TB
  subgraph L1["1. AWS proves identity"]
    direction LR
    E1["Instance profile gives the instance<br/>gcp-bigquery-wif-role"]
  end
  subgraph L2["2. WIF provider decides who is admitted"]
    direction LR
    E2["Provider aws-provider trusts AWS account 111122223333<br/>Attribute condition: account AND role must match"]
  end
  subgraph L3["3. GCP IAM decides what they can do"]
    direction LR
    E3a["roles/iam.workloadIdentityUser on the SA<br/>(only principalSet .../attribute.aws_role/gcp-bigquery-wif-role)"]
    E3b["roles/bigquery.jobUser on the project<br/>(may submit query jobs)"]
    E3c["roles/bigquery.dataViewer on dataset wif_lab only<br/>(may read that dataset)"]
  end
  L1 --> L2 --> L3
```

| Layer | Control | Revoke access by |
|---|---|---|
| AWS identity | IAM role attached to the instance profile | Detaching or changing the role |
| Federation admission | Provider `--account-id` + `--attribute-condition` | Tightening the condition, or disabling the provider/pool |
| Impersonation | `roles/iam.workloadIdentityUser` binding on the SA | Removing the binding |
| Query rights | `roles/bigquery.jobUser` on the project | Removing the project binding |
| Data rights | `roles/bigquery.dataViewer` on `wif_lab` | Revoking the dataset grant |

**Attribute mapping used:**

| Google attribute | Source | Example value |
|---|---|---|
| `google.subject` | `assertion.arn` | `arn:aws:sts::111122223333:assumed-role/gcp-bigquery-wif-role/i-0abc...` |
| `attribute.aws_account` | `assertion.account` | `111122223333` |
| `attribute.aws_role` | `assertion.arn.extract('assumed-role/{role_name}/')` | `gcp-bigquery-wif-role` |

The `extract()` removes the variable session suffix (the instance ID), so the IAM binding can target *the role* rather than one specific session.

---

## 4. Repository layout

```text
PEMS/
├── README.md                          # this document
├── .gitignore                         # keeps .env, *.pem and wif-config.json out of git
├── .env.example                       # template for your real values (committed)
├── .env                               # your real values (git-ignored)
├── wif-config.example.json            # redacted sample of the generated config (committed)
├── wif-config.json                    # real generated config (git-ignored)
├── my-key-pair.pem                    # SSH key for EC2 login. SECRET: git-ignored
├── app/
│   ├── test_auth.py                   # proves the token exchange works
│   └── bigquery_test.py               # runs the BigQuery query
└── doc/
    └── aws-gcp-wif-bigquery-lab.md    # original lab guide
```

> `wif-config.json` holds no secret, but it does reveal your project number and service account, so it's git-ignored along with `.env` and `*.pem`.

---

## 5. AWS side setup

### 5.1 Create the IAM role

IAM console → **Roles** → **Create role**:

1. Trusted entity type: **AWS service** → Service: **EC2** → Use case: **EC2**.
2. **Add permissions:** select nothing and click Next. The role needs no AWS permissions; it's used purely as an identity.
3. Name: `gcp-bigquery-wif-role`.

The wizard generates this **trust policy**, which only says who may *assume* the role:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Principal": { "Service": "ec2.amazonaws.com" },
      "Action": "sts:AssumeRole"
    }
  ]
}
```

> Don't paste this into "Create inline policy". A permissions policy can't contain `Principal`. To edit an existing role, use its **Trust relationships** tab.

### 5.2 Launch the EC2 instance

| Setting | Value |
|---|---|
| Name | `gcp-wif-test` |
| AMI | Amazon Linux 2023 |
| Type | `t3.micro` |
| Region | `us-east-1` |
| Key pair | `my-key-pair` |
| IAM instance profile | `gcp-bigquery-wif-role` (Advanced details; or later via Actions → Security → Modify IAM role) |
| Metadata | **IMDSv2 required** |
| Security group | SSH (22) from **your IP only**, or use EC2 Instance Connect |
| Egress | HTTPS (443) and DNS |

> **Cost:** EC2, public IPv4 and any NAT gateway incur charges. Stop or terminate when you're not using them.

### 5.3 Verify the AWS identity

From your Mac:

```bash
chmod 400 my-key-pair.pem
ssh -i my-key-pair.pem ec2-user@YOUR_EC2_PUBLIC_DNS
```

On EC2:

```bash
sudo dnf install -y python3 python3-pip
aws sts get-caller-identity
```

Expected output: an ARN of the form `arn:aws:sts::111122223333:assumed-role/gcp-bigquery-wif-role/i-...`. No `aws configure` and no access keys are needed. If you see "Unable to locate credentials", the instance profile isn't attached.

---

## 6. GCP side setup

Run everything in this section in **Google Cloud Shell**, not on EC2.

### 6.1 Variables and APIs

Either upload your `.env` to Cloud Shell and run `set -a; source .env; set +a`, or export the values by hand:

```bash
export PROJECT_ID="your-project-id"
export AWS_ACCOUNT_ID="111122223333"
export AWS_ROLE="gcp-bigquery-wif-role"
export POOL_ID="aws-wif-pool"
export PROVIDER_ID="aws-provider"
export SA_NAME="bigquery-wif-sa"
export DATASET="wif_lab"
export LOCATION="EU"

gcloud config set project "$PROJECT_ID"
export PROJECT_NUMBER=$(gcloud projects describe "$PROJECT_ID" --format='value(projectNumber)')
export SA_EMAIL="${SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"

gcloud services enable iam.googleapis.com iamcredentials.googleapis.com \
  sts.googleapis.com cloudresourcemanager.googleapis.com bigquery.googleapis.com \
  --project="$PROJECT_ID"
```

### 6.2 BigQuery sample data

```bash
bq --project_id="$PROJECT_ID" --location="$LOCATION" mk --dataset "${PROJECT_ID}:${DATASET}"

bq --project_id="$PROJECT_ID" --location="$LOCATION" query --use_legacy_sql=false \
  "CREATE TABLE \`${PROJECT_ID}.${DATASET}.customers\` AS
   SELECT 1 AS id, 'John' AS name, 'London' AS city
   UNION ALL SELECT 2, 'Sarah', 'Manchester'
   UNION ALL SELECT 3, 'David', 'Bristol'"
```

### 6.3 Service account with least privilege

```bash
gcloud iam service-accounts create "$SA_NAME" \
  --display-name="BigQuery WIF Test Service Account"

# May submit query jobs in the project
gcloud projects add-iam-policy-binding "$PROJECT_ID" \
  --member="serviceAccount:${SA_EMAIL}" --role="roles/bigquery.jobUser"

# May read ONLY the wif_lab dataset
bq --project_id="$PROJECT_ID" --location="$LOCATION" query --use_legacy_sql=false \
  "GRANT \`roles/bigquery.dataViewer\` ON SCHEMA \`${PROJECT_ID}.${DATASET}\`
   TO 'serviceAccount:${SA_EMAIL}'"
```

No key is created for this service account, now or ever.

### 6.4 Workload identity pool and AWS provider

```bash
gcloud iam workload-identity-pools create "$POOL_ID" \
  --location=global --display-name="AWS Workload Identity Pool"

gcloud iam workload-identity-pools providers create-aws "$PROVIDER_ID" \
  --location=global --workload-identity-pool="$POOL_ID" \
  --account-id="$AWS_ACCOUNT_ID" --display-name="AWS EC2 Provider" \
  --attribute-mapping="google.subject=assertion.arn,attribute.aws_account=assertion.account,attribute.aws_role=assertion.arn.extract('assumed-role/{role_name}/')" \
  --attribute-condition="attribute.aws_account == '${AWS_ACCOUNT_ID}' && attribute.aws_role == '${AWS_ROLE}'"
```

- The **pool** is a container for external identities. Keep it dedicated to this one trust relationship, because principal sets are scoped to the pool.
- The **provider** trusts one AWS account, and its **attribute condition** admits only one role from it. Every other identity is rejected at the token exchange.

### 6.5 Allow the AWS role to impersonate the service account

```bash
gcloud iam service-accounts add-iam-policy-binding "$SA_EMAIL" \
  --role="roles/iam.workloadIdentityUser" \
  --member="principalSet://iam.googleapis.com/projects/${PROJECT_NUMBER}/locations/global/workloadIdentityPools/${POOL_ID}/attribute.aws_role/${AWS_ROLE}"
```

> The principal URI must use the project **number** (`123456789012`), not the project ID.

Verify:

```bash
gcloud iam workload-identity-pools providers describe "$PROVIDER_ID" \
  --location=global --workload-identity-pool="$POOL_ID"
gcloud iam service-accounts get-iam-policy "$SA_EMAIL"
gcloud iam service-accounts keys list --iam-account="$SA_EMAIL" --managed-by=user   # should be empty
```

---

## 7. Connect the two: credential configuration

Generate the configuration that tells `google-auth` how to perform the exchange:

```bash
gcloud iam workload-identity-pools create-cred-config \
  "projects/${PROJECT_NUMBER}/locations/global/workloadIdentityPools/${POOL_ID}/providers/${PROVIDER_ID}" \
  --service-account="$SA_EMAIL" --aws --enable-imdsv2 --output-file=wif-config.json
```

What each field in [`wif-config.json`](wif-config.json) means:

| Field | Value | Meaning |
|---|---|---|
| `type` | `external_account` | Federated credential, not a key |
| `audience` | `//iam.googleapis.com/projects/123456789012/.../providers/aws-provider` | Which pool and provider to exchange against |
| `subject_token_type` | `urn:ietf:params:aws:token-type:aws4_request` | The subject token is a SigV4-signed AWS request |
| `token_url` | `https://sts.googleapis.com/v1/token` | Google STS endpoint |
| `credential_source.imdsv2_session_token_url` | `http://169.254.169.254/latest/api/token` | Use IMDSv2 session tokens |
| `credential_source.url` | `.../iam/security-credentials` | Where to fetch the AWS role credentials |
| `credential_source.regional_cred_verification_url` | `https://sts.{region}.amazonaws.com?Action=GetCallerIdentity...` | The request that gets signed and verified |
| `service_account_impersonation_url` | `...bigquery-wif-sa@...:generateAccessToken` | Which service account to impersonate |

**This file contains no secret.** On its own it can't produce a token. Still protect its *integrity*: if someone modified it, they could point the app at a different provider or service account.

Download it from Cloud Shell (⋮ → Download) and copy it to EC2:

```bash
# From your Mac
scp -i my-key-pair.pem wif-config.json app/test_auth.py app/bigquery_test.py \
  ec2-user@YOUR_EC2_PUBLIC_DNS:/home/ec2-user/
```

---

## 8. Run the application on EC2

### 8.1 Environment

```bash
mkdir -p ~/wif-lab && mv ~/test_auth.py ~/bigquery_test.py ~/wif-lab/ && cd ~/wif-lab
python3 -m venv .venv && source .venv/bin/activate
pip install --upgrade google-auth google-cloud-bigquery requests

chmod 600 ~/wif-config.json
cat >> ~/.bashrc <<'EOF'
export GOOGLE_APPLICATION_CREDENTIALS=/home/ec2-user/wif-config.json
export GOOGLE_CLOUD_PROJECT=your-project-id
EOF
source ~/.bashrc
```

> Amazon Linux 2023's default `python3` is 3.9, which triggers `FutureWarning`s from the Google libraries. They're harmless. To remove them, run `sudo dnf install -y python3.11` and create the venv with `python3.11 -m venv .venv`.

### 8.2 Test the token exchange: [`app/test_auth.py`](app/test_auth.py)

```bash
python3 test_auth.py
```

Expected output: `Authentication successful`, a credential type, an expiry roughly an hour away, and `Valid credentials: True`. The token itself is never printed.

### 8.3 Query BigQuery: [`app/bigquery_test.py`](app/bigquery_test.py)

```bash
python3 bigquery_test.py
```

Actual result (2026-11-26):

```text
Executing BigQuery query...
{'id': 1, 'name': 'John', 'city': 'London'}
{'id': 2, 'name': 'Sarah', 'city': 'Manchester'}
{'id': 3, 'name': 'David', 'city': 'Bristol'}
Query completed successfully
```

The query is capped with `maximum_bytes_billed=100_000_000` as a cost guard.

---

## 9. Security verification

These tests deliberately break one link of the chain at a time, to prove each control is enforced. Only modify the lab's own resources, restore each change afterwards, and allow a few minutes for IAM changes to propagate. Each script run starts a new process and fetches fresh tokens; a long-running process could keep using an existing token until it expires.

```mermaid
flowchart LR
  T2["Wrong AWS role"] -->|fails at| X1["Google STS<br/>attribute condition"]
  T3["No workloadIdentityUser"] -->|fails at| X2["IAM Credentials<br/>getAccessToken denied"]
  T4["No jobUser"] -->|fails at| X3["BigQuery<br/>jobs.create denied"]
  T5["No dataViewer"] -->|fails at| X4["BigQuery<br/>tables.getData denied"]
```

| # | Test | How | Expected | Result |
|---|---|---|---|---|
| 1 | Correct AWS role | Run `bigquery_test.py` | 3 rows returned | ✅ Passed 2026-11-26 |
| 2 | Different AWS role | Create `gcp-wif-wrong-role` (EC2, no permissions), swap it onto the instance via Modify IAM role, wait until `aws sts get-caller-identity` shows it, run `test_auth.py` | `RefreshError`: rejected by attribute condition | ⏳ Pending |
| 3 | Remove impersonation | `gcloud iam service-accounts remove-iam-policy-binding` for `roles/iam.workloadIdentityUser` | `iam.serviceAccounts.getAccessToken` denied | ⏳ Pending |
| 4 | Remove Job User | `gcloud projects remove-iam-policy-binding ... roles/bigquery.jobUser` | `bigquery.jobs.create` denied | ⏳ Pending |
| 5 | Remove Data Viewer | `REVOKE \`roles/bigquery.dataViewer\` ON SCHEMA ...` | `bigquery.tables.getData` / access denied | ⏳ Pending |
| 6 | Other dataset | Query a dataset the SA has no grant on | Access denied | ⏳ Pending |
| 7 | Destructive action | Check `bigquery.tables.delete` without mutating (prefer a permissions check) | Permission denied | ⏳ Pending |
| 8 | Token refresh | Keep a client running beyond 1 hour, then query again | SDK refreshes silently | ⏳ Pending |

Restore commands for tests 3–5 are the matching `add-iam-policy-binding` / `GRANT` commands from [Section 6](#6-gcp-side-setup).

---

## 10. Logging and auditing

In GCP **Logs Explorer**:

```text
protoPayload.serviceName="sts.googleapis.com"
OR protoPayload.serviceName="iamcredentials.googleapis.com"
OR protoPayload.serviceName="bigquery.googleapis.com"
```

- **STS** token exchange events show the AWS ARN as the authenticating principal.
- **IAM Credentials** `GenerateAccessToken` events show the federated principal impersonating `bigquery-wif-sa`. That gives you attribution back to the AWS role and instance, which a key can't provide.
- **BigQuery** job events show the query and the service account that ran it.

Data Access audit logs for STS and IAM Credentials may need enabling (IAM & Admin → Audit Logs). On the AWS side, CloudTrail records the instance's role activity. Logging can incur costs.

```mermaid
flowchart LR
  A["STS / IAM Credentials /<br/>BigQuery audit logs"] --> B["Cloud Logging"] --> C["Log Router sink"] --> D["Pub/Sub"] --> E["Enterprise SIEM"]
```

---

## 11. Network requirements

No VPN and no inbound connection from GCP to AWS are needed. All traffic is outbound HTTPS from EC2 to public Google APIs.

| Endpoint | Port | Purpose |
|---|---:|---|
| `169.254.169.254` | 80 | EC2 instance metadata (IMDSv2), local to the instance |
| `sts.googleapis.com` | 443 | Google token exchange |
| `iamcredentials.googleapis.com` | 443 | Service account impersonation |
| `bigquery.googleapis.com` | 443 | Queries and results |
| `sts.us-east-1.amazonaws.com` | 443 | AWS CLI identity check (Google STS calls AWS STS itself during the exchange) |

Private subnets can reach these through a NAT gateway or an egress proxy.

---

## 12. Troubleshooting

| Symptom | Check |
|---|---|
| `Unable to locate credentials` (AWS CLI) | Instance profile attached? IMDSv2 hop limit? |
| `invalid_grant` at STS | AWS identity verification, clock skew |
| Rejected by attribute condition | Actual caller ARN, account ID, role name in the condition |
| `iam.serviceAccounts.getAccessToken` denied | `workloadIdentityUser` binding; principal URI uses the project **number** |
| `bigquery.jobs.create` denied | `roles/bigquery.jobUser` on the project |
| `bigquery.tables.getData` denied | `roles/bigquery.dataViewer` on the dataset |
| `Invalid project ID 'YOUR_GCP_PROJECT_ID'` | `GOOGLE_CLOUD_PROJECT` still holds the placeholder. Export the real project ID (hit during this lab) |
| Dataset not found | Project, dataset name and `EU` location |
| Timeouts | DNS, security group egress, NACLs, NAT, proxy |
| Python 3.9 `FutureWarning`s | Harmless; use Python 3.11 to silence them |

---

## 13. Production hardening

- **Prevent keys entirely:** enforce the org policy `iam.disableServiceAccountKeyCreation`.
- **Dedicated identities:** one AWS role and one service account per workload; one pool per trust boundary.
- **Narrow conditions:** keep the account + role condition; consider separate AWS accounts per environment.
- **Protect the instance, since it *is* the identity:** IMDSv2 required with hop limit 1, no SSH (use SSM Session Manager), patched AMIs, minimal software.
- **Protect config integrity:** deploy `wif-config.json` through your configuration management and make it read-only.
- **Least privilege on data:** table- or dataset-level grants; authorized views; column- and row-level security where appropriate.
- **Perimeter controls:** WIF is not a network perimeter or an exfiltration control. Add VPC Service Controls with ingress rules for the external identity, and restrict egress.
- **Direct resource access:** evaluate granting BigQuery roles directly to the federated `principalSet` (no service account impersonation) where supported, and compare the audit attribution.
- **Cost guards:** `maximum_bytes_billed`, custom quotas, budgets and alerts.
- **Monitoring:** route STS / IAM Credentials / BigQuery audit logs to your SIEM and alert on denied token exchanges.
- **Enterprise layout:** Project A holds the pools and providers, Project B the service accounts, Project C the datasets. Use the pool project's **number** in principal URIs.

---

## 14. Cleanup

Delete only the resources created for this lab, and only once you've finished with them.

**AWS:** terminate `gcp-wif-test`; delete `gcp-bigquery-wif-role` (and `gcp-wif-wrong-role` if you created it); release any Elastic IP or NAT gateway.

**GCP (Cloud Shell):**

```bash
bq rm -r -f -d "${PROJECT_ID}:${DATASET}"
gcloud projects remove-iam-policy-binding "$PROJECT_ID" \
  --member="serviceAccount:${SA_EMAIL}" --role="roles/bigquery.jobUser"
gcloud iam service-accounts delete "$SA_EMAIL"
gcloud iam workload-identity-pools delete "$POOL_ID" --location=global
```

Deleted pools are soft-deleted for 30 days, so the same pool ID can't be reused immediately. Don't disable shared APIs or delete the project automatically.

---

## 15. References

- [Workload Identity Federation with other clouds](https://cloud.google.com/iam/docs/workload-identity-federation-with-other-clouds)
- [Workload Identity Federation overview](https://cloud.google.com/iam/docs/workload-identity-federation)
- [BigQuery IAM roles and permissions](https://cloud.google.com/iam/docs/roles-permissions/bigquery)
- [`gcloud iam workload-identity-pools create-cred-config`](https://cloud.google.com/sdk/gcloud/reference/iam/workload-identity-pools/create-cred-config)
- [Best practices for using Workload Identity Federation](https://cloud.google.com/iam/docs/best-practices-for-using-workload-identity-federation)
- [EC2 instance metadata service (IMDSv2)](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/configuring-instance-metadata-service.html)
