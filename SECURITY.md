# Security Policy

## Supported Versions

Only the latest release series and the current `main` development branch receive security fixes:

| Version | Supported          |
| ------- | ------------------ |
| 0.3.x   | :white_check_mark: |
| < 0.3.0 | :x:                |

`dunamodmanager` is currently in alpha (`0.3.x`). Upgrading to the latest published release is the
recommended way to receive security fixes.

---

## Reporting a Vulnerability

If you discover a security vulnerability in **dunamodmanager**, please report it responsibly:

1. **Do NOT open a public GitHub issue or pull request** for undisclosed security vulnerabilities.
2. Submit a report privately via **GitHub Security Advisories** under the repository's **Security**
   tab (`https://github.com/dunarand/dunamodmanager/security/advisories/new`).
3. Do not include live API keys, OAuth tokens, or unredacted personal data in public issues or
   diagnostic exports.

Please include:

- A detailed description of the vulnerability.
- The affected DMM version and installation method (AppImage, release installer, or source
  checkout).
- Proof-of-concept steps or a minimal reproduction scenario.
- Assessment of potential impact (e.g. arbitrary file overwrite, credential exposure).

We will acknowledge receipt within 48 hours and work with you to remediate and publish a security
advisory.

---

## Security Model & Invariants

`dunamodmanager` enforces strict security boundaries designed for desktop Linux gaming:

### 1. Unprivileged Execution (No `sudo`)

- Neither the application, the AppImage, nor its installation/uninstallation scripts (`install.sh`,
  `uninstall.sh`) should ever be run as `root` or with `sudo`.
- All configuration, database, staging, and downloaded mod files reside within standard user XDG
  directories (`~/.config`, `~/.local/share`, `~/.cache`, `~/.local/state`).

### 2. Archive Safety & Traversal Guards (Zip Slip)

- All mod archive extraction (`.zip`, `.7z`, `.rar`, `.tar`) and symlink/hardlink deployment recipes
  strictly enforce path sanitization: every extracted file and linked destination is verified to
  resolve strictly within the designated destination root (`resolve().is_relative_to(...)`).
- Path traversal attempts, symlink escapes, and directory escapes trigger immediate cancellation and
  automatic rollback of staged files.

### 3. API Key & Credential Storage

- Credential storage requires a working system backend for the `keyring` library, such as GNOME
  Keyring or KWallet. Without one, credential reads may return no saved value and saves fail with a
  keyring error such as `NoKeyringError`. DMM has no in-memory session fallback.
- API keys and tokens are **never written to application logs** (`dmm_*.log`) or `settings.json`.
- For development containers and headless development, `DMM_DEV_CONTAINER=1` enables plaintext
  storage in `~/.config/dunamodmanager/.dev_keyring.json` (under `$XDG_CONFIG_HOME` when set) with
  permissions `0600`. Set `DMM_DEV_PLAINTEXT_KEYRING=1` to enable this explicitly or
  `DMM_DEV_PLAINTEXT_KEYRING=0` to disable it even in a dev container. Use this mode only with
  development credentials.

### 4. Verified Updates & Atomic Writes

- Personal x86_64 AppImage self-updates verify downloaded artifacts against the published SHA-256
  digest before atomically replacing the executable and retaining a rollback backup.
- Configuration and state files are written atomically using temporary files, `flush()`, `fsync()`,
  and `os.replace()` to reduce the risk of corruption on failure or interruption.

### 5. Diagnostic Exports

- When exporting diagnostics with `dmm log export --out dmm-diagnostics.json`, review the generated
  file for personal information (such as usernames or local filesystem paths) before sharing it
  publicly.
