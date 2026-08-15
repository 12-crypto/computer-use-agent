# Computer-Use Automation System — Technical Report

**Candidate take-home project for interface.ai engineering role**
**Target application**: ParaBank (https://parabank.parasoft.com) — login `john` / `demo`

---

## Architecture

The system is structured as a single Python process with six cleanly separated modules:

```
agent/       # LLM discovery loop: observe → decide → act
artifact/    # Pydantic schema + serialization
replay/      # Deterministic replay engine (zero LLM calls)
guardrails/  # Allowlist, risk classifier, PII redactor
escalation/  # Stuck detection, intervention request, CDP handoff
evidence/    # Logs, screenshots, saved artifacts from real runs
tests/       # pytest suites for Phase 1, 3, and 4 acceptance criteria
```

**Why single-process, no queues, no database?**

The brief explicitly prioritized a credible design story over infrastructure complexity. The important design challenges — locator fallback chains, typed replay results, error-handler contracts, escalation handoff — are all orthogonal to whether tasks run in a queue. Adding Celery, Kafka, or Postgres would obscure the core design and add operational overhead that isn't warranted at this stage. The JSON/YAML-on-disk storage is a deliberate choice: artifacts are version-controlled alongside code, human-readable without tooling, and trivially portable. A database migration path (when multi-tenant scale demands it) is described in the Heterogeneity section.

**Data flow**:

```
Discovery:   ParaBank ─── Playwright ─── observer.py ─── LLM (Claude)
                                              ↓
                                         loop.py (transcript)
                                              ↓
                                         compiler.py
                                              ↓
                                         Artifact (JSON file)

Replay:      Artifact ─── executor.py ─── Playwright ─── ParaBank
               ↑                                              ↓
             inputs{}                              checkpoint_evaluator
                                                          ↓
                                                   ReplayResult (typed)
```

The LLM is **only** in the discovery path. The compiled artifact is the replay unit — it contains no LLM-facing fields and makes no LLM calls.

---

## Artifact Schema

The artifact schema (`artifact/schema.py`) is the central contract of the system. Every design decision flows from it.

### Locator fallback chain

Each `Step` carries a `StepLocator` with a **primary** strategy and an ordered list of **fallbacks**:

```python
class StepLocator(BaseModel):
    primary: LocatorStrategy     # Preferred: role+name (semantic, stable)
    fallbacks: list[LocatorStrategy]  # Degradation path
    timeout_ms: int              # Per-strategy bounded wait
```

Strategy ordering (from most to least preferred):

| Kind | Playwright API | Stability |
|------|---------------|-----------|
| `role` | `get_by_role(role, name=...)` | Highest — ARIA semantics |
| `label` | `get_by_label(text)` | High — form label association |
| `text` | `get_by_text(text)` | Medium — visible text |
| `placeholder` | `get_by_placeholder(text)` | Medium |
| `css` | `page.locator(selector)` | Low — structural |
| `xpath` | `page.locator("xpath=...")` | Low — fragile |
| `frame_child` | `frame_locator(...)` | Legacy frameset support |

Raw CSS/XPath are **never** the primary strategy. They appear only as last-resort fallbacks. This is enforced by a `test_transfer_funds_primary_locator_is_role_or_label` acceptance test.

### Per-step checkpoints

Every `Step` declares a `CheckpointCondition` that must pass before the executor advances:

```python
class Step(BaseModel):
    checkpoint: CheckpointCondition  # Required — no silent failure assumption
```

Nine checkpoint types cover every verification pattern: `TEXT_PRESENT`, `TEXT_ABSENT`, `ELEMENT_VISIBLE`, `ELEMENT_ENABLED`, `URL_MATCHES`, `URL_CONTAINS`, `ATTRIBUTE_EQUALS`, `PAGE_TITLE_CONTAINS`, `ELEMENT_COUNT_GTE`.

### ReplayResult — typed discriminated union

The replay engine returns a real type, not a log message:

```python
@dataclass class Success:           # All output_schema fields extracted
    outputs: dict[str, Any]

@dataclass class BusinessOutcome:   # Expected non-success (insufficient funds, etc.)
    kind: str                       # maps to ErrorHandler.kind_label
    detail: str                     # raw signal text found on page

@dataclass class Failure:           # Unexpected, unrecoverable error
    step: str                       # step_id where failure occurred
    expected: str                   # what the checkpoint expected
    observed: str                   # what was actually on the page
    evidence_ref: str               # path to screenshot at failure point

ReplayResult = Union[Success, BusinessOutcome, Failure]
```

`BusinessOutcome` is critical: it means "the flow reached a known, valid non-success state" — not a crash, not a bug. Insufficient funds is a business outcome. Invalid account is a business outcome. Both are declared in `error_handlers` and returned to the caller as expected results.

### No sensitive values stored

The artifact describes field *shape* (type, validation regex, example placeholder), never captured runtime values. The `redactor.py` layer is applied at all log write points as a defense-in-depth measure, but the primary guarantee is architectural: artifacts contain `"example": "[REDACTED:account_number]"`, not real account IDs.

---

## Determinism & Error Handling

### Why determinism matters

A replay run must be predictable. Given the same artifact and inputs, it must:
1. Execute exactly the same steps in the same order.
2. Fail at exactly the same checkpoint if something is wrong.
3. Return the same result type for the same page state.

There are no LLM calls in replay. No probabilistic decisions. The artifact is the complete specification.

### Error classification — three-way, never binary

The `error_handlers` list in the artifact declares every known failure mode. The `error_classifier.py` scans the page after each step and classifies any detected signal:

```
detected signal → error_handler match → response_class:
  business_outcome → BusinessOutcome(kind, detail)   # Expected, return to caller
  recoverable      → attempt recovery_action, retry  # Transient, try once
  hard_failure     → Failure + trigger escalation    # Unrecoverable
```

The executor never proceeds past an unexpected state. Checkpoint failure + no error signal = `Failure`. Checkpoint failure + known signal = `BusinessOutcome` or `Failure` based on `response_class`. The binary "pass/fail" model was explicitly rejected in favor of this three-way classification.

### Checkpoint-before-advance contract

The executor never advances to the next step without evaluating the current step's checkpoint. The implementation:

```python
for step in artifact.steps:
    _perform_action(page, step, inputs)
    error_result = classify_error(page, artifact, step.step_id)
    checkpoint_passed, detail = evaluate_checkpoint(page, step.checkpoint)
    if not checkpoint_passed:
        return classify_or_fail(...)
    # Only advance here
```

This is the core determinism guarantee: the artifact is the truth, and the page must match it at every step.

---

## Heterogeneity & Multi-Tenant

### Extending to legacy web apps (framesets, table layouts, no test IDs)

The `StepLocator` model supports this via the `frame_child` strategy kind:

```python
class LocatorStrategyKind(str, Enum):
    FRAME_CHILD = "frame_child"  # frame_selector + inner element resolution
```

For a legacy app using framesets:
1. The discovery agent's observer captures the inner frame's ARIA tree by iterating `page.frames`.
2. The compiled artifact uses `frame_child` as the primary locator for any elements inside `<frameset>` / `<iframe>`.
3. The replay executor's `locator_resolver.py` handles `FRAME_CHILD` by calling `page.frame_locator(frame_sel)` first, then resolving the inner element.

For table-layout apps with no semantic roles:
1. Primary strategy falls back to `text` (visible label text).
2. Fallback chain adds `css` selectors based on structural position (e.g. `td:nth-child(2) input`).
3. Checkpoints use `TEXT_PRESENT` rather than element-based checks, since table-layout apps rarely have stable IDs.

For desktop apps via OS accessibility APIs:
- The `observer.py` and `actor.py` modules are browser-specific. For desktop, the equivalent modules would use `pywinauto` (Windows) or `atomaccessibility` / `ApplicationServices` (macOS) to capture the OS accessibility tree (MSAA/UIA on Windows, AXUIElement on macOS).
- The `Artifact`, `Step`, `StepLocator`, and `CheckpointCondition` schemas are intentionally browser-agnostic. A desktop executor would implement the same `replay(artifact, inputs, ...)` interface but resolve locators against the OS accessibility tree instead of Playwright.
- The `LocatorStrategyKind.ROLE` maps directly to UIA's `ControlType` on Windows and `AXRole` on macOS — the same semantic role concept, different API.
- This is a real extension path, not implemented in this take-home (see Cuts section).

### Multi-tenant: `app_signature` + override layer

The `AppSignature` model fingerprints the target application using stable landmarks:

```python
class AppSignature(BaseModel):
    app_name: str           # e.g. "CoreBanking Pro 4.2"
    domain_pattern: str     # e.g. "*.bankvendor.com"
    landmark_elements: list[str]  # Stable ARIA headings/landmarks
    structural_fingerprint: Optional[str]  # SHA-256 of login page structure
```

When ten banks all run the same vendor's core-banking software, the base artifact (recorded once against the reference deployment) is shared. Per-tenant differences are captured in an **override layer** (not implemented but designed):

```yaml
# tenant_overrides/acme_bank.yaml
tenant_id: "acme_bank"
base_artifact: "transfer-funds@1.0.0"
step_overrides:
  step-005:  # Transfer Funds nav link
    locator:
      primary:
        kind: "text"
        name: "Move Money"  # Acme Bank relabeled the nav item
  step-010:  # Submit button
    locator:
      primary:
        kind: "role"
        role: "button"
        name: "Send Transfer"  # Different button label
```

At replay time, the executor loads the base artifact and merges the tenant override layer before executing. Steps with no override use the base locator; steps with overrides use the tenant-specific locator. This means:
- **Re-recording is never required** for per-tenant label differences.
- **The artifact schema is shared** — tenants don't get different schemas, just different locator values.
- **`app_signature` matching** determines which base artifact applies to a given tenant URL, enabling automatic tenant routing without hardcoded tenant IDs.

---

## Escalation & Handoff

### Stuck detection

Four concrete triggers (implemented in `escalation/stuck_detector.py`):

| Trigger | Condition |
|---------|-----------|
| `max_steps_exceeded` | Loop iteration count > configured max |
| `repeated_no_op` | Same action signature N consecutive times with no page state change |
| `unrecognized_dialog` | Modal appeared with no matching `error_handler` |
| `hard_failure` | Error classifier returned a `hard_failure` response class |

### Freeze → write → expose → wait → resume

When escalation triggers:
1. **Freeze**: Automation stops all actions. Browser stays open.
2. **Write**: `intervention_request.json` is written with full context: goal, current step, stuck reason, action history, screenshot path, session handle (CDP URL).
3. **Expose**: `cdp_info.json` is written with the Chrome DevTools Protocol WebSocket URL.
4. **control_owner**: Flipped from `agent` to `human` in the intervention record.
5. **Wait**: The automation polls for `operator_done.sentinel` in the evidence directory.
6. **Resume**: Sentinel found → read operator action log → flip `control_owner` back to `agent` → return live page to caller.

### CDP bridge — real mechanism, not a screenshot

The operator console (`escalation/mock_operator.html`) attaches to the **same live browser context** via CDP. This is not a new session, not a screenshot viewer — the operator sees and controls the exact pixels and DOM the automation was using. Playwright exposes this via `browser.ws_endpoint`.

The operator UI is deliberately minimal (the brief explicitly asks for this). The control-transfer mechanism (CDP endpoint + sentinel file) is real and would work with any CDP-compatible client (Chrome DevTools, Puppeteer, a real operator console).

---

## Safety

### Three-layer guardrails stack

```
1. Allowlist (guardrails/allowlist.py)
   - Default-deny: URL + action type must match a declared rule
   - Checked before every action in both discovery and replay
   - Config: guardrails/config/allowlist.yaml
   - Explicit blocks for production banking domains (*.bank.com, *.chase.com, etc.)

2. Risk classifier (guardrails/risk_classifier.py)
   - READ: navigate, assert, extract, wait — unattended OK
   - WRITE: type, select, clear — unattended OK
   - IRREVERSIBLE: final submits, transfers, payments — BLOCKED by default

3. Redactor (guardrails/redactor.py)
   - Applied at all log write points (transcript, evidence logs, artifact values)
   - Patterns: SSN, credit card, 5-12 digit account numbers, hex tokens, emails
   - Primary defense: artifacts describe field shape, never store captured values
```

### Why BLOCK (not warn) for IRREVERSIBLE actions

In a financial context, allowing automation to silently submit money transfers is unacceptable. A "warn and log" approach provides no guarantee — if the system can proceed past a warning, the warning is decorative.

The design choice: `IRREVERSIBLE` actions are hard-blocked by default. The caller must explicitly pass `human_approved=True` or `allow_unattended_irreversible=True` to proceed. In production, `human_approved=True` would be set by a human-in-the-loop approval workflow; `allow_unattended_irreversible=True` is for test environments only and is named explicitly so it can't be set by accident.

This also means the audit log always shows whether a human explicitly approved a financial submission — traceable for compliance.

### Redaction is defense-in-depth

The primary safety guarantee is architectural: artifacts never store values, only shapes. The redactor is the second line of defense for cases where a runtime value accidentally appears in a log (e.g. the LLM echoes a credential in its reasoning). Both layers are needed; neither alone is sufficient.

---

## Cuts

The following were deliberately omitted to keep the project scoped correctly. These are not oversight — they are explicit design decisions.

### Mocked operator UI (`escalation/mock_operator.html`)

The operator console is a minimal HTML page. It displays intervention context and guides the operator through the handback flow by showing the `touch sentinel` command to run. A production operator console would:
- Serve a real local HTTP server to read/write files directly.
- Embed a CDP-attached screen view of the live browser session.
- Support keyboard/mouse injection so the operator controls the browser from the console.
- Integrate with an on-call / paging system (PagerDuty, etc.).

**Why cut**: The brief explicitly says "Mock the operator UI itself (a bare page is fine) but make the control-transfer mechanism real." The CDP bridge mechanism (WS endpoint + sentinel file) is real; the UI is intentionally minimal.

### No desktop implementation

The schema is designed for desktop extensibility (FRAME_CHILD, role-based locators that map to UIA/AX). The actual `pywinauto` / `atomaccessibility` executor is not built. Desktop automation would require a Windows or macOS test environment that is outside the scope of this take-home.

**Next step**: A `DesktopExecutor` implementing the same `replay(artifact, inputs)` interface, using `pywinauto.Application` on Windows or `atomaccessibility` on macOS as the backend.

### No multi-tenant override implementation

The `app_signature` model and override-layer design are described in detail (see Heterogeneity section). The YAML override schema is designed. The executor that merges base + tenant overrides is not built.

**Next step**: An `OverlayResolver` that takes a base `Artifact` and a `TenantOverride` YAML and produces a merged `Artifact` for execution.

### No vector-search or fuzzy locator matching

A more robust production system would use embedding-based fuzzy matching when exact locator strategies fail — finding the "closest" element to a description rather than failing hard. This is particularly valuable for apps that frequently update element labels. Not implemented; the fallback chain handles most real-world variation.

### No queue / distributed execution

The system is single-process by design (per the brief). A production-scale system would queue replay jobs and run multiple browsers in parallel. The artifact is the unit of work — it would map cleanly to a job payload.

---

*Written as part of the interface.ai engineering take-home. All code is original work.*
