# Computer-Use Automation System (interface.ai Take-Home)

An automated back-office banking software agent system for **ParaBank** (Parasoft's public demo banking app at `https://parabank.parasoft.com/parabank`).

The system uses an LLM to discover UI flows once ("computer use"), records them as typed, versioned, replayable artifacts (`JSON`/`YAML`), and replays those artifacts deterministically without an LLM in the loop. It enforces safety guardrails and supports human escalation/handoff via Chrome DevTools Protocol (CDP).

---

## 📁 Repository Structure

```
.
├── README.md               # Quickstart & setup documentation
├── REPORT.md               # Architectural write-up (7 mandatory sections)
├── requirements.txt        # Python dependencies
├── agent/                  # Discovery agent loop & compiler
│   ├── observer.py         # ARIA accessibility tree observer
│   ├── llm_client.py       # Anthropic tool-calling client
│   ├── actor.py            # Playwright action execution
│   ├── loop.py             # Observe-decide-act discovery loop
│   ├── compiler.py         # Compiles transcripts to Artifacts
│   └── discovery_runner.py # Discovery CLI entry point
├── artifact/               # Schema definitions & serialization
│   ├── schema.py           # Pydantic v2 models (Artifact, Step, ReplayResult)
│   ├── serialization.py    # Load/save JSON utilities
│   └── examples/           # Pre-built validated artifacts
│       ├── transfer_funds.json
│       └── account_lookup.json
├── replay/                 # Deterministic replay engine
│   ├── locator_resolver.py # Fallback chain resolver (primary -> fallbacks)
│   ├── checkpoint_evaluator.py # Per-step condition evaluator
│   ├── error_classifier.py # 3-way error signal classifier
│   ├── executor.py         # Zero-LLM deterministic executor
│   └── replay_runner.py    # Replay CLI entry point
├── guardrails/             # Safety & security controls
│   ├── allowlist.py        # Default-deny URL/action checker
│   ├── risk_classifier.py  # Action risk classifier (READ/WRITE/IRREVERSIBLE)
│   ├── redactor.py         # Sensitive data redactor (PII/credentials)
│   └── config/
│       └── allowlist.yaml  # Domain allowlist configuration
├── escalation/             # Human escalation & handoff
│   ├── stuck_detector.py   # Stuck condition detector
│   ├── intervention.py     # Intervention request builder
│   ├── cdp_bridge.py       # Live CDP session bridge
│   ├── handoff_manager.py  # Control-owner state manager
│   ├── mock_operator.html  # Operator UI console
│   └── handoff_demo.py     # Handoff escalation CLI demo
├── evidence/               # Execution logs, screenshots, and outputs
│   ├── discovery_run_1/    # Phase 2 discovery evidence
│   ├── replay_success/     # Phase 3 clean replay evidence
│   ├── replay_error/       # Phase 3 business outcome error evidence
│   └── escalation_demo/    # Phase 5 handoff evidence
└── tests/                  # Test suites
    ├── test_schema.py      # Phase 1 acceptance tests
    └── test_guardrails.py  # Phase 4 acceptance tests
```

---

## ⚙️ Installation & Setup

1. **Clone & Setup Environment**:
   ```bash
   cd Assignment_Interface
   python3 -m pip install -r requirements.txt
   python3 -m playwright install chromium
   ```

2. **Environment Variables** (for Phase 2 discovery):
   ```bash
   export ANTHROPIC_API_KEY="your-anthropic-key-here"
   ```

---

## 🚀 Running the Project

### Phase 1: Artifact Schema Validation Tests
Run acceptance tests for the Pydantic schema and example artifacts:
```bash
python3 -m pytest tests/test_schema.py -v
```

### Phase 2: Discovery Loop
Run the LLM discovery loop to observe ParaBank and compile a replay artifact:
```bash
python3 -m agent.discovery_runner \
  --goal "Log in as john/demo, transfer $50 from account X to account Y, and reach confirmation." \
  --run-id discovery_run_1 \
  --capability-id transfer-funds \
  --evidence-dir evidence/discovery_run_1
```

### Phase 3: Deterministic Replay (Zero LLM Calls)
Execute the replay engine using the compiled artifact:

1. **Clean Replay (Success)**:
   ```bash
   python3 -m replay.replay_runner \
     --artifact artifact/examples/transfer_funds.json \
     --inputs '{"from_account_id": "12345", "to_account_id": "12456", "amount": "50"}' \
     --evidence-dir evidence/replay_success \
     --allow-unattended-irreversible
   ```

2. **Error / Exceptional State Replay (`BusinessOutcome`)**:
   ```bash
   python3 -m replay.replay_runner \
     --artifact artifact/examples/transfer_funds.json \
     --inputs '{"from_account_id": "12345", "to_account_id": "12456", "amount": "50000"}' \
     --evidence-dir evidence/replay_error \
     --allow-unattended-irreversible
   ```

Or run both replay runs together:
```bash
python3 scripts/run_live_replays.py
```

### Phase 4: Guardrails & Security
Run acceptance tests for allowlisting, risk classification, and PII redaction:
```bash
python3 -m pytest tests/test_guardrails.py -v
```

### Phase 5: Escalation & Handoff
Demonstrate stuck-detection, intervention request generation, and CDP control handoff:
```bash
python3 -m escalation.handoff_demo
```
While running, open `escalation/mock_operator.html` in your browser to inspect intervention context or simulate operator control handback.

---

## 📊 Summary of Phase Deliverables

- **Phase 1**: Artifact Pydantic schema with primary+fallback locators, per-step checkpoints, and `Success`/`BusinessOutcome`/`Failure` discriminated union return types.
- **Phase 2**: Observe-decide-act discovery loop using accessibility trees (ARIA), producing raw transcripts and compiling clean decoupled artifacts.
- **Phase 3**: Replay engine executing with **0 LLM calls**, reporting clean `Success` outputs or classified `BusinessOutcome` (e.g. `insufficient_funds`).
- **Phase 4**: Guardrails enforcing allowlisting (YAML rules), risk classification gating (`IRREVERSIBLE`), and string/dictionary PII redaction.
- **Phase 5**: Stuck-detection triggers freezing browser sessions, building `intervention_request.json`, exposing CDP endpoints, flipping `control_owner`, and logging operator handback.
- **Phase 6**: Comprehensive write-up in `REPORT.md` covering architecture, schemas, determinism, heterogeneity, safety, and explicit engineering cuts.
