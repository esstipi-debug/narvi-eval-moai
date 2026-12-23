# Proprietary Technical Evaluation License (Read-Only)

**Licensor / Owner:** Marcos Stipicich (`esstipi-debug`)  
**Authorized Evaluator:** MoAI (`mo-ai.cl`), represented by **Sebastián Cuevas**, together with authorized internal technical reviewers designated in writing by MoAI and accepted by Licensor  
**Repository:** `esstipi-debug/narvi-eval-moai`  
**Effective Term:** 14 calendar days from the date Licensor provides the evaluation snapshot URL to MoAI (**revocable at any time** by Licensor, including by making the repository private or removing it from GitHub)

---

## 1. Grant of Limited Evaluation Rights
Subject to strict compliance with this License and the executed bilateral Non-Disclosure Agreement, Licensor grants the Authorized Evaluator a **limited, non-exclusive, non-transferable, non-sublicensable, strictly read-only license** to:
1. Access and clone the publicly hosted evaluation snapshot at `esstipi-debug/narvi-eval-moai` solely for local, confidential technical due diligence by the Authorized Evaluator.
2. Execute the bundled automated test suites and local synthetic demonstrations (`narvi-plataforma/servir.py`, `kern`, `erp-control-seam`) solely to evaluate software architecture, deterministic rigor, control boundaries, and verification coverage.

Hosting this snapshot at a public GitHub URL for frictionless evaluation access does **not** place any proprietary component in the public domain, does **not** grant an open-source license, and does **not** authorize access, copying, or use by any party other than the Authorized Evaluator.

## 2. Explicit Restrictions & Prohibitions
The Authorized Evaluator **SHALL NOT**, directly or through any third party:
- Deploy, run, or integrate any part of this codebase in production, staging client environments, or commercial/internal supply-chain operations.
- Copy, fork, mirror, redistribute, publish, disclose, or make the source code, tests, schemas, or benchmarks available outside the authorized MoAI evaluation team.
- Modify, extract algorithms from, or create **derivative works** based on this repository.
- Use any part of this repository to train machine-learning models or to design/build competing products or services.

## 3. Term, Revocation & Destruction
This evaluation license expires automatically **14 calendar days** after Licensor delivers the evaluation snapshot URL to MoAI and may be **revoked at any time** with immediate effect upon written notice or upon making the repository private or removing it from GitHub. Upon expiration or revocation, the Authorized Evaluator must promptly and permanently delete all local clones, container images, virtual environments, caches, and extracts derived from this repository.

## 4. Intellectual Property & Governing Law
All title, copyright, and intellectual property rights in this repository remain the exclusive property of Licensor under **Chilean Law No. 17.336 on Intellectual Property** and applicable Chilean commercial/confidentiality law, with competent jurisdiction in Santiago, Chile.

## 5. Separate Open-Source Component Notice
The sole MIT-licensed component included in this repository is:
- [`contracts/event-envelope/envelope.py`](contracts/event-envelope/envelope.py) (with [`contracts/event-envelope/LICENSE`](contracts/event-envelope/LICENSE), Copyright (c) 2026 Marcos Stipicich).

Third-party reference classifications and open-source Python runtime dependencies are documented in [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md). All remaining code, tests, configurations, and documentation in this repository are strictly Proprietary and governed solely by Sections 1–4 above.
