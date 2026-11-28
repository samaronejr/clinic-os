# R4i socket-path release instruction

The orchestrator directed this bounded release-harness fix after the diagnosis
of `50143e92343ea31f19e6577ed38ba2a5a7716d64`. Its original SC-5 was
`d3e456d19edc47f3918b894eced1dfff`: 16,749 passed, 11 failed at socket bind,
and coverage was 93.59%. All 44 previously negative IDs from `a8b64f3e`
passed. These are historical observations, not rows of a new certificate.

Use a short, private, exclusively owned pytest base; calculate the longest
pathname in bytes and refuse at **104 or greater**, before the one-shot
marker and test execution. Prove the old 108-byte configuration is rejected.
Leave application, socket-using browser tests, containment, and Redis staging
unchanged. The change is a separate harness-only commit directly on
`50143e92`. The orchestrator authorized exactly one full SC-5 **on that new
commit** and conditional publication after fresh gates and native receipt/ID
equality, followed by remote readback and scoped cleanup. No additional
design consultation or repeat full invocation on `50143e92` is authorized.

The process split remains the orchestrator's decision in `decision-r4i.md`;
the socket-path repair is also the orchestrator's decision. Neither is
independent review or permission to deploy.
