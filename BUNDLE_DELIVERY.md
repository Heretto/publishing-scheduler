# Bundle Delivery

Delivers publish bundle ZIPs from completed Heretto publishing jobs to a customer-configured SFTP server or Amazon S3 bucket — one bundle per DITA map, sent automatically after each successful schedule run.

## How it works

1. A schedule runs and triggers one or more Heretto publish jobs. The job stays **Running** while Heretto works.
2. A background publish status poller checks each publish in Heretto: one that is running every 15 seconds, one still waiting in Heretto's queue only every 60 seconds by default. Time spent queued never counts as failure. Once every publish is done, the job becomes **Completed** if all of them succeeded or **Failed** if any failed. Only on success does the scheduler store a `pending_delivery` record per publish, pointing to the Heretto file ID and publish ID. A publish that fails in Heretto never creates a delivery.
3. A background delivery poller (60-second interval by default) calls the Heretto bundle endpoint for each pending record. When Heretto signals the bundle is ready (HTTP 200), the scheduler streams the ZIP to a local temp file and uploads it to the configured target.
4. Each bundle is named from the target's [bundle filename template](#bundle-filename-optional), or `{document-name}_{UTC-timestamp}.zip` when no template is set, and delivered independently. Multiple maps in one schedule produce multiple files.

The poller retries up to 60 times (~1 hour window) before marking a delivery permanently failed, accommodating long PDF generation or large DITA OT jobs.

---

## Configuring delivery on a schedule

Delivery is **optional and per-schedule**. To enable it:

1. Open a schedule (create or edit).
2. Scroll to the **Publish Delivery** section.
3. Check **Deliver publish bundles after each job completes**.
4. Choose a target type — **SFTP** or **Amazon S3** — and fill in the fields below.

### SFTP

| Field | Required | Notes |
|---|---|---|
| Host | Yes | Hostname or IP of the SFTP server |
| Port | Yes | Default 22 |
| Username | Yes | |
| Password | Yes | Stored encrypted; shown masked (***) after saving |
| Remote Path | No | Directory on the server; defaults to `/` |
| Host Key | Yes | The server's SSH public key — see below |
| Bundle filename | No | How delivered ZIPs are named — see [Bundle filename](#bundle-filename-optional) |

#### Obtaining the host key

The host key field is required for all internet-facing connections. It prevents man-in-the-middle attacks by verifying the server's identity before transmitting credentials and content.

**Step 1 — run ssh-keyscan from a terminal** (use your server's actual port with `-p`; non-standard ports such as 2222 are supported):

```bash
ssh-keyscan -p 22 sftp.example.com
```

Replace `22` with your actual port and `sftp.example.com` with your server hostname.

**Step 2 — identify the right output line:**

`ssh-keyscan` may return multiple lines (one per key type). Prefer `ssh-ed25519` if available, then `ecdsa-sha2-*`, then `ssh-rsa`. The line looks like:

```
sftp.example.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGq8...
```

**Step 3 — paste the line into the Host Key field.**

You can paste the whole line (including the hostname prefix) or just the `keytype base64data` part — both are accepted.

#### Provider-specific notes

| Provider | Where to find the host key |
|---|---|
| AWS Transfer Family | AWS Console → Transfer Family → Server → "Server host key" tab |
| FileZilla Server | Admin UI → Server → Host key fingerprint (run `ssh-keyscan` against the public hostname for the full key) |
| WinSCP / ProFTPD / OpenSSH | Run `ssh-keyscan` as above; the server admin can also export the key from `/etc/ssh/ssh_host_*_key.pub` |
| Managed hosting (Kinsta, Cloudways, etc.) | Provider dashboard → SFTP section → host key or fingerprint field. If only a fingerprint is shown, run `ssh-keyscan` to get the full key. |

### Amazon S3

| Field | Required | Notes |
|---|---|---|
| Bucket | Yes | Must already exist; no bucket creation |
| Region | Yes | e.g. `us-east-1` |
| Access Key ID | Yes | IAM user credential |
| Secret Access Key | Yes | Stored encrypted; shown masked (***) after saving |
| Key Prefix | No | Optional path prefix inside the bucket, e.g. `heretto/bundles/`. Files land at `prefix/filename.zip`. |

**Minimum IAM policy required:**

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": "s3:PutObject",
      "Resource": "arn:aws:s3:::your-bucket-name/*"
    }
  ]
}
```

Using an IAM user scoped to `s3:PutObject` on a single bucket is recommended over broader credentials.

### Bundle filename (optional)

Both target types have a **Bundle filename** field. Leave it blank for the default `{document-name}_{UTC-timestamp}.zip`, or enter a template: fixed text plus `{tokens}` that are filled in for each publish. The `.zip` extension is added if you leave it off.

| Token | Value |
|---|---|
| `{document}` | Map name, without the file extension |
| `{ditaval}` | DITAVAL file name, without the extension (several DITAVALs are joined with `_`) |
| `{schedule}` | Schedule name |
| `{scenario}` | Publishing scenario name |
| `{locale}` | Locale, or `source` |
| `{date}` | UTC date, `YYYYMMDD` |
| `{timestamp}` | UTC date and time, `YYYYMMDDThhmmssZ` |
| `{job_id}` | First 8 characters of the job id |

For example, `AcmeDocs_{document}` delivers a map called `UserGuide.ditamap` as `AcmeDocs_UserGuide.zip`. The form shows an example name as you type, and the token chips insert tokens for you.

- **Keep `{document}` in the template when a schedule has several maps.** It is the only token that differs between the maps of one run, so without it every map is delivered under the same name and each overwrites the previous one. The form warns about this.
- **Leaving out `{timestamp}` means each run overwrites the previous run's bundle.** That is what you want when the receiving system always picks up one fixed name; add `{timestamp}` or `{date}` to keep every delivery.
- Characters other than letters, digits, `_`, `-` and `.` are replaced with `_`, and path separators, `..` and a leading `.` are removed, so a template can never write outside the remote path. Names are capped at 200 characters.
- An unknown token such as `{docment}` is rejected when you save. A template that renders to an empty name fails the delivery with a clear error.
- If the template uses `{ditaval}`, the DITAVAL's file name is looked up in Heretto at delivery time; if that lookup fails, the delivery is retried on the next poll.

### Folder inside the ZIP (optional)

Both target types also have **Put the files in a folder named after the bundle**. It is off by default, which delivers Heretto's bundle exactly as produced.

Every Heretto bundle starts with the same wrapper folders, `ot-output/<output format>/…`. Extracting several bundles into one place therefore makes `ot-output`, `ot-output 2`, `ot-output 3`, and so on. With this option on, the scheduler repacks each bundle before uploading: the wrapper folders are removed and the files go directly inside a folder named after the ZIP.

| | |
|---|---|
| Heretto's bundle | `ot-output/scorm/imsmanifest.xml` |
| Delivered as `AcmeDocs_UserGuide.zip` | `AcmeDocs_UserGuide/imsmanifest.xml` |

- The folder name is the delivered file name without `.zip`, so it follows the [bundle filename template](#bundle-filename-optional).
- Only the wrapper folders common to every file in the bundle are removed, and at most two levels (`ot-output` and the output format). A bundle with several output formats keeps each format's folder (`AcmeDocs_UserGuide/scorm/…`, `AcmeDocs_UserGuide/pdf/…`) so files cannot collide. Folders below that level are kept as they are.
- File contents are copied unchanged. Entries are written as plain files, and an entry whose path could escape the folder (`..`, an absolute path) fails the delivery instead of being delivered.
- A bundle that unpacks to more than `REPACK_MAX_UNCOMPRESSED_BYTES` (default 20 GiB) or holds more than `REPACK_MAX_FILES` (default 200,000) entries is refused; the size is counted as the data is copied, since a crafted ZIP can understate it.
- A bundle with no files fails the delivery with a clear error.
- Repacking reads the downloaded bundle and writes a second copy before uploading, so it needs temporary disk space for both and adds a little time per bundle. This is negligible for typical bundles and noticeable for very large ones.

---

## Security

### SFTP

- **Transport encryption:** SFTP runs over SSH. All data — credentials and bundle content — is encrypted in transit using standard SSH cipher suites.
- **Server authentication:** The host key field enforces strict server identity verification. Connections to servers whose key does not match the stored value are rejected immediately, preventing MITM attacks. This is equivalent to HTTPS certificate validation for SSH.
- **Credential storage:** SFTP passwords are encrypted at rest using Fernet (AES-128-CBC + HMAC-SHA256) derived from the `ENCRYPTION_KEY` environment variable. They are never returned in plaintext through the API — only the `***` mask token is shown after initial save.

### S3

- **Transport encryption:** boto3 uploads via HTTPS with full TLS certificate validation. There is no option to disable this.
- **Credential storage:** Secret access keys are encrypted at rest identically to SFTP passwords.

---

## Operational notes

### Settings

```env
PUBLISH_STATUS_POLL_INTERVAL_SECONDS=15   # How often running jobs are checked against Heretto
PUBLISH_QUEUED_POLL_INTERVAL_SECONDS=60   # How often publishes still queued in Heretto are checked
PUBLISH_QUEUE_TIMEOUT_SECONDS=86400       # A publish queued this long fails the job (backstop)
PUBLISH_RUN_TIMEOUT_SECONDS=7200          # A publish processing this long after starting fails the job
DELIVERY_UPLOAD_TIMEOUT_SECONDS=1800      # Longest a single upload may take before it is cancelled
DELIVERY_MAX_BUNDLE_BYTES=5368709120      # Largest bundle that will be downloaded (5 GiB)
DELIVERY_ALLOW_PRIVATE_HOSTS=false        # Allow SFTP targets on private addresses
REPACK_MAX_UNCOMPRESSED_BYTES=21474836480 # Largest a bundle may unpack to when the folder option is on (20 GiB)
REPACK_MAX_FILES=200000                   # Most entries a bundle may hold when the folder option is on
DELIVERY_POLL_INTERVAL_SECONDS=60   # How often the poller checks for pending deliveries
DELIVERY_MAX_POLL_ATTEMPTS=60       # Max attempts before marking a delivery failed (~1 hour at 60s intervals)
```

### Reliability and limits

- **SFTP uploads are atomic.** A bundle is uploaded as `<name>.zip.part` and renamed into place when complete, so whatever picks up files on the server never sees a half-written bundle, and a failed upload leaves no truncated file under the real name. (If the server lacks OpenSSH's `posix-rename`, the old file is removed and the new one renamed.)
- **Uploads can be cancelled.** An upload that exceeds `DELIVERY_UPLOAD_TIMEOUT_SECONDS` (default 1800) stops at its next progress callback instead of carrying on in the background. Raise it for very large bundles on slow links.
- **S3 uploads use multipart.** Large bundles are sent in parts and retried part by part (a single PUT cannot exceed 5 GB), with connect and read timeouts set.
- **Download limit.** A bundle larger than `DELIVERY_MAX_BUNDLE_BYTES` (default 5 GiB) is refused, by its declared size and again as it downloads.
- **Credential problems are reported, not waited out.** If Heretto answers the bundle download with 401 or 403, the delivery fails at once with a clear message. Other 4xx answers still mean "not ready yet" and are retried.
- **SFTP hosts.** A host that resolves to a private or loopback address is refused when the target is saved and again at delivery, unless `DELIVERY_ALLOW_PRIVATE_HOSTS=true` (for an SFTP server inside your own network). Only an organization admin can set or remove a delivery target.

### Delivery status

Delivery state is stored in the `pending_deliveries` table. Each row passes through: `pending` → `delivering` → `completed` (or `failed`). A delivery target being disabled after a job runs will cause any pending rows for that schedule to be marked `failed` on the next poller tick.

### What happens on failure

If a delivery fails (network error, bad credentials, full disk on the SFTP server), the row is marked `failed` and the error is logged. The schedule continues to run normally — delivery failure does not affect the Heretto publish job result or future schedule runs.

### Changing credentials

Edit the schedule and save. For masked fields (`***`), leave the field unchanged to keep the stored credential. Enter a new value to replace it.

### Removing a delivery target

Uncheck **Deliver publish bundles after each job completes** and save. This removes the stored target configuration including encrypted credentials. Any already-pending deliveries for in-progress jobs will be marked `failed` on the next poller tick.

---

## Architecture

```
Schedule run
    └── JobExecutorService.execute()      ← submits publishes; job stays "running"
                        │
                        ▼ (every 15s)
            PublishStatusPoller.tick()        ← GET /files/{id}/publishes/{id} per publish
                    └── finalize_job()        ← job → completed / failed
                            └── _create_pending_deliveries()   ← only on success
                        │
                        ▼
            pending_deliveries table
                        │
                        ▼ (every 60s)
            DeliveryPollerService._tick()
                    ├── _delivery_filename()   ← applies the filename template
                    ├── _download_bundle()     ← GET /files/{id}/publishes/{id}/assets-all
                    │       200 → stream ZIP to temp file
                    │       4xx → not yet ready, retry next tick
                    │       5xx → raise (row stays pending)
                    ├── repack_bundle()        ← optional: files into a folder named after the ZIP
                    └── client.deliver()
                            ├── SFTPDeliveryClient  (paramiko, RejectPolicy + host key)
                            └── S3DeliveryClient    (boto3, HTTPS)
```

## Database schema

Three additions to the existing schema (migration `003_add_bundle_delivery`):

**`delivery_targets`** — one row per schedule (unique constraint on `schedule_id`)

| Column | Type | Notes |
|---|---|---|
| id | UUID | PK |
| schedule_id | UUID | FK → schedules, cascade delete |
| type | VARCHAR(20) | `sftp` or `s3` |
| config_encrypted | LargeBinary | Fernet-encrypted JSON blob of all config fields |
| enabled | Boolean | |

**`pending_deliveries`** — one row per publish job × per DITA map

| Column | Type | Notes |
|---|---|---|
| id | UUID | PK |
| job_history_id | UUID | FK → job_history, cascade delete |
| file_id | TEXT | Heretto file ID |
| publish_id | TEXT | Heretto publish job ID |
| document_name | TEXT | Human-readable name for filename generation |
| status | TEXT | `pending`, `delivering`, `completed`, `failed` |
| attempts | Integer | Incremented each poller tick |
| last_polled_at | DateTime | |
| delivered_at | DateTime | Set on success |
| error | TEXT | Last error message if failed |

**`job_history.publish_jobs`** — TEXT column, JSON array with one entry per publish, written by the executor and kept up to date by the publish status poller. Each entry holds `{fileId, publishId, documentName}`, what a filename template needs (`scenarioId`, `locale`, `ditavalIds`), and Heretto's latest state: `state` (`SUBMITTED` until first polled, then `ADDED`, `QUEUED`, `IN_PROGRESS`, `WAITING` or `DONE`), `result` (`SUCCESS` or `FAIL`, once `DONE`) and `message`. No migration was needed, because this lives in the existing column.

The bundle filename template and the folder option are stored as `filename_template` and `named_folder` inside the encrypted `delivery_targets.config_encrypted` blob.
