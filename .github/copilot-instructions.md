\# Project context: Production Tool (extends the existing STM32 Firmware Manager)



Goal: evolve this Python/PySide6 tool into a factory "Production Tool" that runs one

guided production session per device. NO real backend is built now: every cloud

function sits behind an interface with a local mock implementation, so a real

HTTPS/mTLS backend can be plugged in later without changing the production logic.



\## Production flow (stages, in order)

1\. Start session: operator serial number + station identity, detect programmer and target.

2\. Hardware identification over SWD: HW\_ID (PC0-PC3, 16 codes) + MCU UID (reuse existing code).

3\. Resolve approved release for HW\_ID from a release catalog (provider interface;

&#x20;  local JSON implementation now). Use the approved release tag + commit SHA, never Git HEAD.

4\. Compatibility gate: unknown HW\_ID / no approved release / incompatible target => BLOCK

&#x20;  PROGRAMMING (no erase, no write).

5\. Fetch the exact approved release from GitHub (pinned tag/commit, commit SHA must match).

&#x20;  Verify signed manifest (Ed25519), SHA-256 hashes, XML version, flash layout. Fail closed.

6\. Program flash via SWD (existing STM32CubeProgrammer service), honoring the memory policy.

7\. Verify: readback/hash, reset, check boot status, confirm running version.

8\. Configuration provisioning over UART (key generation on device, CSR, certificate

&#x20;  install, signed/encrypted config written to external flash, readback hash check).

9\. Sensor sanity tests over UART (temperature+humidity, gyroscope, camera, flashlight,

&#x20;  RGB LEDs, serial flash read/verify).

10\. Report: write result, release traceability and failure history to a local records

&#x20;   store through the CloudClient interface. Only close factory access after all PASS.



\## Rules

\- Do not break or remove existing features (UART upload, SWD flash, HW identity, GitHub inspection).

\- Every stage returns a result object (stage, status, error\_code, diagnostics) and every

&#x20; failure goes through one central failure handler (stop, record stage/code/diagnostics,

&#x20; controlled retry, never leave a partial success).

\- Fail closed on any verification error. Never log secrets, private keys or full UIDs.

\- Cloud, CA/HSM, catalog and device-side secure firmware are replaced by interfaces +

&#x20; local mocks/simulators. Mark all draft protocols clearly in docs.

\- The tool must support general STM32 MCUs through device profiles (JSON per MCU/family),

&#x20; never hard-coded F103 constants. F103RBT6 stays as one supported profile (no regression).

\- The real target is a TrustZone STM32 (Cortex-M33). Profiles declare: DBGMCU device ID,

&#x20; flash/RAM layout, page/sector size, TrustZone support, secure/non-secure flash regions,

&#x20; option bytes (TZEN, RDP, secure boot address, watermarks), GPIO register layout, SWD settings.

\- Multi-image programming (bootloader + secure + non-secure) is a first-class feature.

\- Option-byte or RDP changes (TZEN, RDP regression) are destructive: never done implicitly;

&#x20; require explicit config flag + operator confirmation + audit entry.

\- Device-side secure firmware/TPM are still simulated until real firmware exists.

\- The tool fetches firmware DIRECTLY from GitHub (no backend). Trust comes from an Ed25519-signed

&#x20; release catalog/manifest verified against a public key stored in the tool, not from GitHub

&#x20; itself. Use a read-only fine-grained token or deploy key from env/keyring, never in code or logs.

\- Add pytest tests for each new module (mock hardware, mock serial, mock GitHub).

\- Keep GUI logic separate from production logic (services/ vs ui/).

\- Type hints, small modules, clear docstrings. After each task: run tests and summarize

&#x20; changed files.



\## Target layout (create under the existing package)

production/{session.py,state\_machine.py,results.py,failure\_handler.py}

production/release/{catalog\_provider.py,local\_catalog.py,fetcher.py,manifest\_verify.py,policy.py}

production/provisioning/{uart\_protocol.py,config\_xml.py,mock\_ca.py,provisioning\_flow.py}

production/sanity/{runner.py,tests/\*.py,limits.json}

production/cloud/{interface.py,local\_mock.py}   # https\_mtls\_client.py is a disabled stub

production/records/{store.py,audit\_log.py}

simulator/{device\_simulator.py}

