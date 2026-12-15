# Security Policy

## Supported Versions

Only the latest release and the current `main` development branch receive security fixes:

| Version | Supported          |
| ------- | ------------------ |
| 0.1.x   | :white_check_mark: |
| < 0.1.0 | :x:                |

---

## Reporting a Vulnerability

If you discover a security vulnerability in **dunamodmanager**, please report it responsibly:

1. **Do NOT open a public GitHub issue** for undisclosed security vulnerabilities.
2. Submit a report privately via **GitHub Security Advisories** (under the repository's **Security**
   tab).

Please include:

- A detailed description of the vulnerability.
- Proof-of-concept steps or a minimal reproduction scenario.
- Assessment of potential impact (e.g. arbitrary file overwrite, credential exposure).

We will acknowledge receipt within 48 hours and work with you to remediate and publish a security
advisory.

---

## Security Model & Invariants

`dunamodmanager` enforces strict security boundaries designed for desktop Linux gaming:

### 1. Unprivileged Execution (No `sudo`)

- Neither the application nor its installation script (`install.sh`) should ever be run as `root` or
  with `sudo`.
- All configuration, database, staging, and downloaded mod files reside within standard user XDG
  directories (`~/.config`, `~/.local/share`, `~/.cache`, `~/.local/state`).

### 2. Archive Safety & Traversal Guards (Zip Slip)

- All mod archive extraction (`.zip`, `.7z`, `.rar`, `.tar`) and symlink/hardlink deployment recipes
  strictly enforce path sanitization: Every extracted file and linked destination is verified to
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
