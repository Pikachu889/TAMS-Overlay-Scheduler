# Important Disclaimer

Please read this disclaimer carefully before running, modifying, distributing, or publishing **TAMS (Token-Aware Multipath Scheduling)** or the standalone **`TAMS.exe`** binary.

## 1. Academic Prototype Only — No Warranty or SLA

TAMS is an **academic Computer Networks course project** created solely to demonstrate application-layer multipath chunk scheduling, rate-limit cooldowns, resumable manifests, and SHA-256 integrity verification. It is provided **"AS IS"**, without warranty of any kind, express or implied, and carries **no reliability guarantee, data-retention guarantee, privacy guarantee, or service-level agreement (SLA)**. Do not rely on TAMS for production workloads, critical backups, or irreplaceable data.

## 2. Third-Party Platforms & Terms of Service

**Discord** and **Telegram** are messaging platforms **not designed, intended, or supported for general-purpose file storage**.

- Users are **solely responsible** for reviewing and complying with the Terms of Service, Acceptable Use Policies, API rate limits, privacy rules, and applicable laws of any third-party service (including Discord, Telegram, and Cloudflare R2) before connecting credentials.
- Only use **team-owned, explicitly authorized test accounts, channels, and buckets**.
- External services may rate-limit, delete, expire, or block access to uploaded chunks at any time without notice; a saved local manifest or remote reference does **not** guarantee permanent availability.
- The authors are not affiliated with, endorsed by, or responsible for Discord, Telegram, or Cloudflare, and accept no liability for account restrictions, data loss, or billing charges incurred through use of this software.

## 3. No Payload Encryption — Do Not Upload Sensitive Data

TAMS splits files into binary chunks and computes SHA-256 checksums for **integrity verification only**. It does **not** encrypt file payloads or filenames before transmission or at rest.

- **Do not** upload private, confidential, personal, regulated, or copyrighted material you are not authorized to share.
- Keep all real API credentials inside local, gitignored configuration files (`config.json` or `.env`). Never commit, share, or post credentials, webhook URLs, or personal file contents in issues, pull requests, screenshots, logs, or releases.

## 4. Unsigned Executable & Local Security Notice

- **Unsigned binary:** The promoted Windows x64 `TAMS.exe` release artifact (`v1.2.0`) is **not code-signed**. Windows Defender SmartScreen or antivirus software may display an unknown-publisher warning. Always verify the downloaded file against `SHA256SUMS.txt` before running it.
- **Default Admin authentication hash:** To keep standalone offline demos usable without editing `.env`, the packaged `TAMS.exe` retains the built-in salted PBKDF2-SHA256 Admin password hash by default (no plaintext password is stored in the bundle). **Before sharing or operating in any sensitive environment**, override the Admin credentials using `TAMS.exe --setup-admin` (writes a new salted hash to `<data_dir>\.env`), or set `TAMS_ADMIN_USERNAME=` (empty) to force fail-closed Admin denial.
- **Loopback only by default:** TAMS binds to `127.0.0.1` by default. Do not expose the local service port to untrusted networks or the public internet.
- **Separate views are not full multi-user auth:** User and Admin workspaces separate everyday actions from experiment/operational tools; Guest Activity logs are restricted to the authenticated Admin workspace. Do not treat TAMS as a hardened multi-tenant server.

## 5. Measurement & Benchmark Honesty

Evaluation outputs, charts, and Network Visualizer replays explicitly distinguish **`simulated`**, **`mock`**, and **`live`** measurements. Simulated and mock results reflect bounded local models and synthetic workloads only; they do **not** guarantee identical real-world throughput, latency, or fault-recovery performance.
