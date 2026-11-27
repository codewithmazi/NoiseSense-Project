# Deploying NoiseSense from scratch

This guide rebuilds the whole system, back end and Android app, in a new AWS account. Every
resource is defined in `template.yaml`, so nothing is created by hand in the AWS console.

There are two routes:

- **Route A, automated (recommended):** GitHub Actions tests, deploys and builds the app.
- **Route B, manual:** deploy the back end from AWS CloudShell and build the app on your own
  machine.

Both routes create the same stack. Section 5 checks it works, and section 7 removes it.

## 1. What gets deployed

One CloudFormation stack, `noise-exposure-backend-<env>` in `us-east-1`, containing:

| Tier | Resources |
|---|---|
| Access | Cognito user pool and app client; API Gateway HTTP API with a JWT authoriser (`POST /metrics`, `GET /history`, `GET`/`PUT /settings`) |
| Processing | Lambda functions `noise-ingest`, `noise-threshold`, `noise-summary` (Python 3.12); EventBridge bus `noise-events-<env>`; Step Functions weekly summary on a 7-day schedule |
| Data | DynamoDB table `noise-data-<env>` (on-demand, KMS-encrypted); S3 bucket for summaries; KMS customer-managed key |
| Operations | SNS topic `noise-alerts-<env>`; SQS dead-letter queue; CloudWatch alarms and dashboard `noise-exposure-<env>`; SSM parameters under `/noise/<env>` |

Plus a signed Android APK (`NoiseSense-<version>.apk`) built against that stack.

## 2. Prerequisites

| Need | Route A | Route B | Notes |
|---|---|---|---|
| AWS Academy Learner Lab session | ✓ | ✓ | The template expects the lab's pre-created `LabRole` and creates no IAM roles. In a normal AWS account, an execution role named `LabRole` must exist first. |
| GitHub account and a fork of this repository | ✓ | | |
| Java 17 (`keytool`) | ✓ | ✓ | Only to create the signing key. |
| Flutter 3.47.6, Android SDK, `adb` | | ✓ | The version is pinned in the workflows; others may not build. |
| An Android phone | ✓ | ✓ | Tested only on a Galaxy S9+ running Android 10. |

**Lab values you will need.** In the Learner Lab, start the lab, then open **AWS Details →
AWS CLI: Show**. Copy `aws_access_key_id`, `aws_secret_access_key` and `aws_session_token`.
These expire when the session ends. In CloudShell, find the account ID with:

```bash
aws sts get-caller-identity --query Account --output text
```

The LabRole ARN is then `arn:aws:iam::<ACCOUNT_ID>:role/LabRole`.

**Pick a bucket name.** S3 bucket names are global across all AWS accounts, so the default
`noise-exposure-data-cup2` will already be taken. Use something like
`noise-exposure-data-<ACCOUNT_ID>`.

## 3. Route A: automated deployment with GitHub Actions

### 3.1 Create the app signing key (once)

Android installs only signed apps, and updates must be signed with the same key. Run this on
your own machine, outside the repository folder. Use **one** password for both prompts.

```powershell
keytool -genkeypair -v -storetype PKCS12 -keystore upload-keystore.jks `
  -keyalg RSA -keysize 2048 -validity 10000 -alias upload
keytool -list -v -keystore upload-keystore.jks -alias upload   # must succeed before going on
[Convert]::ToBase64String([IO.File]::ReadAllBytes("$PWD\upload-keystore.jks")) |
  Set-Content -NoNewline keystore.b64
```

On macOS or Linux, use `base64 -w0 upload-keystore.jks > keystore.b64` (macOS: `base64 -i`).
Keep `upload-keystore.jks` and its password somewhere safe. If you lose them, existing installs
cannot be updated. Never commit them: `.gitignore` already blocks `*.jks`, `*.keystore` and
`key.properties`.

### 3.2 Add the secrets and variable to your fork

In the fork, open **Settings → Secrets and variables → Actions**.

| Secret | Value |
|---|---|
| `AWS_ACCESS_KEY_ID` | from AWS Details (changes every lab session) |
| `AWS_SECRET_ACCESS_KEY` | from AWS Details (changes every lab session) |
| `AWS_SESSION_TOKEN` | from AWS Details (changes every lab session) |
| `LAB_ROLE_ARN` | `arn:aws:iam::<ACCOUNT_ID>:role/LabRole` |
| `ALERT_EMAIL` | address that receives noise alerts and alarm notifications |
| `ANDROID_KEYSTORE_BASE64` | full contents of `keystore.b64` |
| `ANDROID_KEYSTORE_PASSWORD` | the keystore password |
| `ANDROID_KEY_PASSWORD` | the same password |
| `ANDROID_KEY_ALIAS` | `upload` |

On the **Variables** tab, add `DATA_BUCKET_NAME` with the bucket name from section 2.
Then delete `keystore.b64`.

### 3.3 Run the release

Either:

- **Actions → Release → Run workflow** on `main` (builds `NoiseSense-0.0.<run>.apk` as a
  downloadable artefact), or
- push a version tag, which also publishes a GitHub Release:

```bash
git tag v1.0.0
git push origin v1.0.0
```

The workflow runs four jobs in order. `test-backend` (cfn-lint and unit tests) and `test-app`
(format, analyser and Flutter tests) run in parallel. `deploy-backend` runs only if both pass,
then reads the stack outputs. `build-app` compiles the APK with those outputs built in, signs it,
and publishes it with a SHA-256 checksum.

After the first deploy, AWS emails `ALERT_EMAIL` two subscription requests: `noise-alerts`
(users' noise alerts) and `noise-ops` (operational alarms, added by CR-28). Click **Confirm
subscription** in both, otherwise those emails never arrive.

From then on, every push to `main` redeploys the back end through `cd.yml`, after its tests
pass. A new APK is built only from the Release workflow.

### 3.4 Install the app

1. On the phone, download `NoiseSense-<version>.apk` from the release (or the run's artefact).
2. Optionally compare its SHA-256 with the `.sha256` file.
3. Allow installs from the browser or file manager when Android asks, then install.
4. Open the app, choose **Sign up**, and enter the code Cognito emails you. Grant the
   microphone permission (and, on Android 13 or later, notifications) when asked.

## 4. Route B: manual deployment

### 4.1 Back end from CloudShell

```bash
git clone https://github.com/<you>/NoiseSense-Project.git
cd NoiseSense-Project
chmod +x deploy.sh
./deploy.sh arn:aws:iam::<ACCOUNT_ID>:role/LabRole dev noise-exposure-data-<ACCOUNT_ID> you@example.com
```

The script builds with `sam build` (or in the SAM build container if Python 3.12 is not
installed), deploys, and prints `UserPoolId`, `UserPoolClientId` and `ApiBaseUrl`. Confirm the
SNS subscription email as in 3.3.

### 4.2 App on your own machine

With the phone connected over USB and USB debugging enabled (`adb devices` lists it):

```powershell
cd noisesense-app
flutter pub get
flutter run --release `
  --dart-define=AWS_REGION=us-east-1 `
  --dart-define=USER_POOL_ID=<UserPoolId> `
  --dart-define=USER_POOL_CLIENT_ID=<UserPoolClientId> `
  --dart-define=API_BASE_URL=<ApiBaseUrl>
```

Without `android/key.properties`, a release build is signed with the debug key. That is fine
for one phone but cannot update an APK from Route A.

## 5. Check the deployment works

Run in CloudShell. Use a synthetic test account only, never a real person's data.

```bash
STACK=noise-exposure-backend-dev
out() { aws cloudformation describe-stacks --stack-name $STACK \
  --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text; }
POOL=$(out UserPoolId); CLIENT=$(out UserPoolClientId); API=$(out ApiBaseUrl)
EMAIL=smoke-test@example.com; PASS='Sm0keTest-2026'

aws cognito-idp sign-up --client-id $CLIENT --username $EMAIL --password "$PASS"
aws cognito-idp admin-confirm-sign-up --user-pool-id $POOL --username $EMAIL
TOKEN=$(aws cognito-idp initiate-auth --auth-flow USER_PASSWORD_AUTH --client-id $CLIENT \
  --auth-parameters USERNAME=$EMAIL,PASSWORD="$PASS" \
  --query AuthenticationResult.AccessToken --output text)

curl -s -X POST "$API/metrics" -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"timestamp":"2026-01-01T00:00:00Z","dbA":45.0,"laeq":44.0}'   # expect 201 "stored"
curl -s "$API/history" -H "Authorization: Bearer $TOKEN"              # expect the reading back
curl -s -o /dev/null -w "%{http_code}\n" "$API/history"               # expect 401 without a token
```

Running the POST a second time returns 200 `duplicate ignored`, because the timestamp is the
idempotency key. Then open the CloudWatch dashboard `noise-exposure-dev`: ingest and threshold
invocations should each have risen. No alert email is sent, because 44 dB(A) is below the
default 70 dB(A) threshold.

## 6. Each new lab session

Learner Lab credentials expire when the session ends. Before running any workflow, replace
`AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` and `AWS_SESSION_TOKEN` in the GitHub secrets.
This is the only manual step in Route A. A workflow run with old values fails at **Configure
AWS credentials** or `sam deploy` with `ExpiredToken`.

## 7. Removing everything

```bash
BUCKET=$(aws cloudformation describe-stacks --stack-name noise-exposure-backend-dev \
  --query "Stacks[0].Outputs[?OutputKey=='BucketName'].OutputValue" --output text)
aws s3 rm "s3://$BUCKET" --recursive        # CloudFormation cannot delete a non-empty bucket
sam delete --stack-name noise-exposure-backend-dev --region us-east-1 --no-prompts
```

This deletes all data and user accounts. The KMS key is scheduled for deletion rather than
deleted at once, so the encrypted data cannot be recovered after the waiting period. GitHub
Releases and secrets stay until you remove them from the fork.

## 8. Troubleshooting

These are failures that actually happened during the project.

| Symptom | Cause | Fix |
|---|---|---|
| `base64: error: invalid input` in **Write signing key** | Secret damaged when pasted | Re-encode with the command in 3.1 and paste the whole file |
| `Cannot recover key` | Key password differs from keystore password (old JKS keystore) | Recreate as PKCS12 with one password (3.1) |
| `Keystore was tampered with, or password was incorrect` | Wrong password for that keystore | Check locally with `keytool -list`; recreate if the password is lost |
| `noise-exposure-data-… already exists` | S3 bucket names are global | Set a unique `DATA_BUCKET_NAME` (section 2) |
| Deploy fails creating an IAM role | The lab forbids role creation | Do not add roles to the template; pass `LabRole` (CR-01) |
| `LabRoleArn` fails its pattern check | ARN not of the form `arn:aws:iam::<12 digits>:role/LabRole` | Re-copy the account ID |
| App lists missing configuration at start | Built without one of the four `--dart-define` values | Rebuild with all four (4.2) |
| No alert emails | SNS subscription not confirmed | Click the link in the AWS email |

## 9. Limits to respect

The Learner Lab allows at most 10 concurrent Lambda executions, and exceeding lab limits can
deactivate the account. This happened once in the project, on 19 October 2026, after a load test.
Load tests in `evaluation/` are rate-capped to stay at or below 80% of any limit. Do not
raise those caps.