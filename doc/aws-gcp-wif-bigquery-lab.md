# AWS to GCP Workload Identity Federation — BigQuery lab

## Instructions for Claude Code

Act as my hands-on cloud engineering tutor. Guide me through each phase below, explain each command before execution, and verify results before proceeding. Ask for actual project/account IDs if missing. Keep AWS and GCP shell commands separate. Do not create service account keys, print access tokens, grant broad administrator roles, or execute destructive cleanup without my approval. Do not assume cloud credentials or resources already exist. Use a disposable test environment and flag costs. Save Python scripts in the working directory. This guide is a proposed lab, not a record of a deployed environment.

## 1. Objective and architecture

An AWS EC2 Python application reads a BigQuery table using short-lived credentials, without a Google service account private key. Use one GCP project initially, AWS N. Virginia region (`us-east-1`) on Amazon Linux 2023, BigQuery EU multi-region, and service account impersonation. The AWS region does not affect WIF; the GCP side is region-independent.

```mermaid
flowchart LR
  subgraph AWS
    APP[EC2 Python application]
    IMDS[IMDSv2 / IAM role]
    IMDS -->|Temporary AWS credentials| APP
  end
  subgraph GCP
    STS[Security Token Service / WIF provider]
    IAM[IAM Credentials API]
    BQ[BigQuery dataset and table]
  end
  APP -->|Signed AWS identity request| STS
  STS -->|Validate identity| ASTS[AWS STS]
  APP -->|Federated token| IAM
  APP -->|Service account OAuth token| BQ
```

The application receives the tokens from the respective APIs; the APIs do not forward the BigQuery request for it. AWS proves identity, WIF establishes trust, and GCP IAM determines resource access.

## 2. AWS setup

In the AWS IAM console: Roles → Create role → trusted entity type **AWS service** → service **EC2** → use case **EC2**. On the Add permissions step select nothing and click Next; no AWS permissions policies are necessary for this basic identity test. Name the role `gcp-bigquery-wif-role`. The wizard generates this trust policy automatically:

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

This is a trust policy, not a permissions policy. Do not paste it into "Create inline policy" — a permissions policy cannot contain `Principal` and the editor will reject it. If editing an existing role, use the role's **Trust relationships** tab → Edit trust policy.

Launch an Amazon Linux 2023 EC2 instance named `gcp-wif-test`, type `t3.micro`, region `us-east-1`, with key pair `my-key-pair`, the role's instance profile attached (Advanced details → IAM instance profile; or later via Actions → Security → Modify IAM role) and IMDSv2 required. Use SSH restricted to your IP or EC2 Instance Connect. Ensure outbound HTTPS and DNS access. EC2, public IPv4 and NAT can incur charges.

From your local machine (the default Amazon Linux user is `ec2-user`; `ubuntu` applies only to Ubuntu AMIs):

```bash
chmod 400 my-key-pair.pem
ssh -i my-key-pair.pem ec2-user@YOUR_EC2_PUBLIC_DNS
```

On EC2 (Amazon Linux uses `dnf`, not `apt`):

```bash
sudo dnf install -y python3 python3-pip unzip
aws --version          # AWS CLI v2 is preinstalled on Amazon Linux 2023
aws sts get-caller-identity
```

`venv` is built into Python on Amazon Linux, so there is no separate `python3-venv` package. Do not install `curl`: `curl-minimal` is preinstalled and conflicts with it.

Expected ARN: `arn:aws:sts::123456789012:assumed-role/gcp-bigquery-wif-role/i-0123456789`. Record the real account ID. No manually configured AWS keys are needed. "Unable to locate credentials" means the instance profile is not attached.

## 3. GCP setup — Cloud Shell

Use a billing-enabled test project. Run the following in Google Cloud Shell, not on EC2. Replace placeholders.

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
gcloud services enable iam.googleapis.com iamcredentials.googleapis.com sts.googleapis.com cloudresourcemanager.googleapis.com bigquery.googleapis.com --project="$PROJECT_ID"
```

## 4. Create BigQuery sample data

```bash
bq --project_id="$PROJECT_ID" --location="$LOCATION" mk --dataset "${PROJECT_ID}:${DATASET}"
bq --project_id="$PROJECT_ID" --location="$LOCATION" query --use_legacy_sql=false \
  "CREATE TABLE \`${PROJECT_ID}.${DATASET}.customers\` AS
   SELECT 1 AS id, 'John' AS name, 'London' AS city
   UNION ALL SELECT 2, 'Sarah', 'Manchester'
   UNION ALL SELECT 3, 'David', 'Bristol'"
```

Verify in BigQuery Explorer or run:

```bash
bq --location="$LOCATION" query --use_legacy_sql=false "SELECT * FROM \`${PROJECT_ID}.${DATASET}.customers\` ORDER BY id"
```

## 5. Create dedicated service account and grant least privilege

```bash
gcloud iam service-accounts create "$SA_NAME" --display-name="BigQuery WIF Test Service Account"
gcloud projects add-iam-policy-binding "$PROJECT_ID" \
  --member="serviceAccount:${SA_EMAIL}" --role="roles/bigquery.jobUser"
bq --project_id="$PROJECT_ID" --location="$LOCATION" query --use_legacy_sql=false \
  "GRANT \`roles/bigquery.dataViewer\` ON SCHEMA \`${PROJECT_ID}.${DATASET}\` TO 'serviceAccount:${SA_EMAIL}'"
```

Job User permits query submission in the project; Data Viewer permits reading the specified dataset (and certain export operations). No private key is created.

## 6. Create workload identity pool and AWS provider

```bash
gcloud iam workload-identity-pools create "$POOL_ID" \
  --location=global --display-name="AWS Workload Identity Pool"
gcloud iam workload-identity-pools providers create-aws "$PROVIDER_ID" \
  --location=global --workload-identity-pool="$POOL_ID" \
  --account-id="$AWS_ACCOUNT_ID" --display-name="AWS EC2 Provider" \
  --attribute-mapping="google.subject=assertion.arn,attribute.aws_account=assertion.account,attribute.aws_role=assertion.arn.extract('assumed-role/{role_name}/')" \
  --attribute-condition="attribute.aws_account == '${AWS_ACCOUNT_ID}' && attribute.aws_role == '${AWS_ROLE}'"
```

The pool contains external identities; the provider validates AWS identity and restricts admission to the specified account and role. The role mapping removes the variable session suffix. Keep this pool dedicated to this trust boundary, since principal sets are pool-scoped.

## 7. Allow impersonation

```bash
gcloud iam service-accounts add-iam-policy-binding "$SA_EMAIL" \
  --role="roles/iam.workloadIdentityUser" \
  --member="principalSet://iam.googleapis.com/projects/${PROJECT_NUMBER}/locations/global/workloadIdentityPools/${POOL_ID}/attribute.aws_role/${AWS_ROLE}"
gcloud iam workload-identity-pools describe "$POOL_ID" --location=global
gcloud iam workload-identity-pools providers describe "$PROVIDER_ID" --location=global --workload-identity-pool="$POOL_ID"
gcloud iam service-accounts get-iam-policy "$SA_EMAIL"
```

Use project NUMBER, not project ID, in the principal set URI.

## 8. Generate external credential configuration

```bash
gcloud iam workload-identity-pools create-cred-config \
  "projects/${PROJECT_NUMBER}/locations/global/workloadIdentityPools/${POOL_ID}/providers/${PROVIDER_ID}" \
  --service-account="$SA_EMAIL" --aws --enable-imdsv2 --output-file=wif-config.json
cat wif-config.json
```

The generated JSON has type `external_account`, provider audience, AWS SigV4 subject token type, STS token URL, service account impersonation URL and AWS metadata credential source. It is not a private key, but protect its integrity. Download it from Cloud Shell and transfer it using your approved access method. Example from your local machine:

```bash
scp -i your-aws-key.pem wif-config.json ubuntu@YOUR_EC2_IP:/home/ubuntu/
```

## 9. EC2 Python application

On EC2:

```bash
mkdir -p ~/wif-lab && cd ~/wif-lab
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade google-auth google-cloud-bigquery requests
export GOOGLE_APPLICATION_CREDENTIALS=/home/ubuntu/wif-config.json
export GOOGLE_CLOUD_PROJECT=YOUR_GCP_PROJECT_ID
chmod 600 "$GOOGLE_APPLICATION_CREDENTIALS"
```

Create `test_auth.py`:

```python
import google.auth
from google.auth.transport.requests import Request

credentials, project = google.auth.default(
    scopes=['https://www.googleapis.com/auth/cloud-platform']
)
credentials.refresh(Request())
print('Authentication successful')
print('Credential type:', type(credentials).__name__)
print('Token expiry:', credentials.expiry)
print('Valid credentials:', credentials.valid)
```

Run `python test_auth.py`. Expected: valid credentials, expiry time, no token printed.

Create `bigquery_test.py`:

```python
import os
from google.cloud import bigquery

project_id = os.environ['GOOGLE_CLOUD_PROJECT']
client = bigquery.Client(project=project_id, location='EU')
query = f'SELECT id, name, city FROM `{project_id}.wif_lab.customers` ORDER BY id'
config = bigquery.QueryJobConfig(maximum_bytes_billed=100_000_000)
print('Executing BigQuery query...')
for row in client.query(query, job_config=config).result():
    print(dict(row))
print('Query completed successfully')
```

Run `python bigquery_test.py`. Expected:

```text
Executing BigQuery query...
{'id': 1, 'name': 'John', 'city': 'London'}
{'id': 2, 'name': 'Sarah', 'city': 'Manchester'}
{'id': 3, 'name': 'David', 'city': 'Bristol'}
Query completed successfully
```

## 10. Authentication sequence

```mermaid
sequenceDiagram
  participant A as Python app
  participant M as EC2 IMDSv2
  participant S as Google STS
  participant W as AWS STS
  participant I as IAM Credentials API
  participant B as BigQuery
  A->>M: Obtain temporary AWS credentials
  M-->>A: Role credentials
  A->>S: Exchange signed GetCallerIdentity request
  S->>W: Verify AWS identity
  W-->>S: Caller identity
  S-->>A: Federated token (if conditions pass)
  A->>I: GenerateAccessToken
  I-->>A: Short-lived service account token
  A->>B: SQL query + OAuth bearer token
  B-->>A: Query results
```

AWS SigV4 proves possession of the AWS role credentials. Google STS performs OAuth token exchange and checks mapped attributes. IAM Credentials issues a service account token, normally valid for one hour. Google Auth manages renewal automatically.

## 11. Network and security

No VPN or inbound GCP-to-AWS connection is required for the public API lab. Private subnets can use controlled NAT or proxy egress. Ensure DNS resolution and TLS validation.

| Endpoint                      | Port | Purpose                       |
| ----------------------------- | ---: | ----------------------------- |
| 169.254.169.254               |   80 | Local EC2 metadata (IMDSv2)   |
| sts.googleapis.com            |  443 | Google token exchange         |
| iamcredentials.googleapis.com |  443 | Service account impersonation |
| bigquery.googleapis.com       |  443 | SQL and results               |
| sts.eu-west-2.amazonaws.com   |  443 | AWS CLI identity test         |

Production considerations: dedicated roles and service accounts; narrow provider conditions; protect metadata and configuration integrity; restrict egress; disable service account key creation where appropriate; dataset/table IAM; VPC Service Controls and approved ingress for external workloads; data residency and token processing location; audit logs; query budgets and quotas. WIF alone is not a network perimeter or an exfiltration control.

## 12. Security verification checklist

Only modify dedicated lab resources, with approval. Restore permissions after each negative test. Allow IAM propagation and refresh credentials between tests; existing tokens may remain valid until expiration.

- [ ] Correct AWS role: authentication and query succeed.
- [ ] Different AWS role: federation rejected.
- [ ] Remove Workload Identity User binding: new impersonation fails.
- [ ] Remove Job User: query submission fails.
- [ ] Remove Data Viewer: table data access fails.
- [ ] Attempt an unauthorised table deletion only against disposable test data: permission denied. Prefer checking permissions without mutation first.
- [ ] Query another restricted dataset: permission denied.
- [ ] Reuse a long-running client beyond token expiry: SDK refreshes credentials.

## 13. Logging and SIEM

In GCP Logs Explorer use:

```text
protoPayload.serviceName="sts.googleapis.com"
OR protoPayload.serviceName="iamcredentials.googleapis.com"
OR protoPayload.serviceName="bigquery.googleapis.com"
```

Enable applicable Data Access audit logs for STS and IAM Credentials; check BigQuery audit logs. Inspect caller identity, delegation, token exchange, query execution and permission denied events. Review AWS CloudTrail where relevant. Logging can incur costs.

```mermaid
flowchart LR
  A[STS / IAM / BigQuery audit logs] --> B[Cloud Logging]
  B --> C[Log Router sink]
  C --> D[Pub/Sub]
  D --> E[Enterprise SIEM]
```

## 14. Troubleshooting

| Symptom                                   | Check                                               |
| ----------------------------------------- | --------------------------------------------------- |
| AWS credentials unavailable               | EC2 instance profile, IMDSv2, environment overrides |
| invalid_grant                             | AWS identity verification and clock skew            |
| Attribute condition rejected              | Actual caller ARN, account and role mapping         |
| iam.serviceAccounts.getAccessToken denied | Workload Identity User binding and principal URI    |
| bigquery.jobs.create denied               | Project Job User role                               |
| bigquery.tables.getData denied            | Dataset Data Viewer role                            |
| Dataset not found                         | Project, dataset and EU location                    |
| Timeout                                   | DNS, proxy, firewall, routing and NAT               |

## 15. Enterprise extension

Repeat with separate projects: Project A owns WIF pools/providers, Project B owns dedicated service accounts, Project C owns BigQuery datasets. Use the pool project's number in external principal URIs and bind the account to data permissions in Project C. Evaluate direct federated access without impersonation where supported. Compare audit attribution, least privilege, network perimeters, central governance, token lifetime and cross-organisation controls.

## 16. Cleanup — requires explicit confirmation

Only delete resources created for this lab. Terminate the EC2 instance, remove dedicated IAM role/profile if no longer needed, and remove any dedicated NAT/EIP resources to avoid ongoing charges. In Cloud Shell:

```bash
bq rm -r -f -d "${PROJECT_ID}:${DATASET}"
gcloud projects remove-iam-policy-binding "$PROJECT_ID" --member="serviceAccount:${SA_EMAIL}" --role="roles/bigquery.jobUser"
gcloud iam service-accounts delete "$SA_EMAIL"
gcloud iam workload-identity-pools delete "$POOL_ID" --location=global
```

Do not disable shared APIs or delete the entire project automatically.

## Official references

- https://cloud.google.com/iam/docs/workload-identity-federation-with-other-clouds
- https://cloud.google.com/iam/docs/workload-identity-federation
- https://cloud.google.com/iam/docs/roles-permissions/bigquery
- https://cloud.google.com/sdk/gcloud/reference/iam/workload-identity-pools/create-cred-config

## Completion criteria

Claude should help me produce a working query, explain each trust and IAM boundary, demonstrate negative tests, identify relevant audit events, and document the actual results. Commands have not been executed in my cloud accounts; verify against current CLI and documentation before making changes.
