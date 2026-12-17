# Security Policy

RailWatch 12306 is a local desktop application. Security issues usually involve local data handling, browser session safety, packaged executable behavior, or unsafe automation around official 12306 pages.

## Supported Versions

`main` is the active development line. The separate `maint/1.1.2-candidate` branch records the maintenance baseline for existing 1.x installations.

### 1.1.2 maintenance candidate

The maintenance build uses Node.js 22 and the Electron 39.8.10 version pinned in `package-lock.json`. [Upstream support for Electron 39 ended on May 5, 2026](https://releases.electronjs.org/schedule). This exception is limited to urgent duplicate prevention, migration and recovery on legacy systems. It provides no assurance of upstream security fixes. Record the exception owner and retirement date before release. Keep new features and the PR 03U runtime upgrade on the 2.0 line. Maintenance fixes ship independently of PR 03U.

- Use the maintenance commit's `.nvmrc`, `.python-version`, `package-lock.json` and `requirements.lock` together. Build with `npm ci` and `npm run package` on Windows. Keep maintenance artifacts and updates separate from the 2.0 candidate.
- Use a compatible official Google Chrome installation with a visible, RailWatch-controlled session and a dedicated profile. Leave personal profiles untouched. Desktop startup alone does not establish browser compatibility. If Chrome cannot be verified, keep recovery local. Login, verification and payment remain under the user's control.
- Recover only legacy 1.x data. Never open a protected directory written by 2.0 with this candidate. Taking over such a directory requires a maintenance build certified under PR 10. Preserve unresolved orders for read-only reconciliation without resubmitting transactions.
- This candidate is not a public release. Complete native macOS 12+ installation and recovery checks on both arm64 and x64 before authorizing 1.1.2 for distribution.

## Reporting A Vulnerability

Use GitHub private vulnerability reporting if available. If private reporting is not enabled, open an issue with minimal reproduction details and do not include secrets or personal data.

Useful reports include:

- Affected version or commit
- Operating system
- Steps to reproduce
- Impact and affected files
- Whether Chrome profile data, cookies, local config, logs or account safety are involved
- Suggested fix, if known

## Sensitive Data

Do not attach or commit:

- `chrome_profile_12306/`
- `user_config.json`
- `ui_preferences.json`
- `railwatch.log` or exported event logs
- Cookies, session storage or browser profile contents
- Screenshots containing identity, account, ticket or order information
- Downloaded ChromeDriver binaries

RailWatch should never upload 12306 cookies, sessions, passwords or local user configuration.

## Security Boundaries

- RailWatch does not crack captchas or bypass login verification.
- RailWatch does not call private 12306 APIs.
- RailWatch does not complete payment for the user.
- Electron renderer code must access native capabilities only through the preload allowlist.
- Python runtime commands must keep destructive actions confirmation-gated.

## ChromeDriver Downloads

- RailWatch may use `npmmirror` metadata to resolve a driver version. It downloads a mirror ZIP only if RailWatch has a built-in SHA-256 checksum for the exact driver version and platform, and checks the ZIP against that checksum before extraction.
- RailWatch downloads official ZIPs from Google's canonical HTTPS storage URLs and rejects redirects. It verifies transfer integrity using Google's `x-goog-hash` MD5 value and checks its built-in SHA-256 checksum when one is available.
- Before replacing an existing driver, RailWatch checks that the extracted executable's `--version` output matches the full selected driver version. Users can also place a manually verified ChromeDriver executable directly in the application data directory.
- When RailWatch starts Chrome without an explicit driver path, Selenium Manager can handle driver resolution and downloads. [Selenium Manager documentation](https://www.selenium.dev/documentation/selenium_manager/#automated-driver-management)
