# Zehnlabs Portfolio Rebalancer Constitution

## Core Principles

### I. SOLID design and separation of concerns

Designs MUST separate concerns, maintain high cohesion and keep coupling low. Group
responsibilities that change for the same reason so unrelated changes stay independent.

All five SOLID principles are mandatory.

- **Single responsibility.** Each component has one reason to change.
- **Open–closed.** Where variation is required, new behavior can be added without
  rewriting the stable rules shared by existing cases.
- **Liskov substitution.** A substitute accepts every input allowed by the contract
  and preserves its guarantees, including failure behavior.
- **Interface segregation.** Callers depend only on the operations they need.
- **Dependency inversion.** High-level policy defines the capabilities it needs.
  Low-level details conform to those contracts without dictating policy.

### II. Strongly typed data

Contributors MUST prefer strongly typed data structures over dictionaries and other
untyped objects. Types MUST make the meaning, required fields and valid states of
the data explicit so that callers can rely on a clear contract.

### III. Research before design and reuse proven packages

Contributors MUST research existing solutions before designing a change. For any
unmet need, they MUST evaluate open-source packages and suggest to the user the use of a well-maintained,
proven package in preference to custom code when it meets the requirements. Any new open-source package added to the repo MUST be explicitly approved by the user.

Contributors MUST cite the sources behind their assessment of package fit,
maintenance and proven use so the user can verify the decision.

- **Fit.** Compare the required behavior and constraints with documented capabilities
  and limitations.
- **Maintenance.** Check how maintainers address reported defects, security issues
  and compatibility changes. Consider the history of fixes and releases in context.
- **Proven use.** Look for popularity, tests covering the required behavior and documented use
  under comparable conditions. Popularity alone does not establish reliability.

User-facing status updates MUST name the package used, explain what it does and
why it was chosen. 

### IV. Explicit user authorization for concurrency

When operations could interfere with one another, contributors MUST explain in
plain English what could happen, how it would affect the user and which solution
they recommend. The explanation MUST include the trade-offs of that recommendation.

Contributors MUST obtain the user's explicit authorization for the proposed
concurrency control before implementing it. General approval of a feature or plan
does not grant that authorization.

## Compliance Review

Reviewers MUST check the applicable principles against the proposed design and the
resulting change. Verify that research preceded design, the design meets the five
SOLID criteria and data contracts make valid states explicit. For package decisions,
check the cited evidence and the rationale for reuse or custom work. For concurrency
controls, verify that the user explicitly authorized the proposed solution before
implementation.

## Governance

Every plan and change MUST undergo the checks in [Compliance Review](#compliance-review).
Reviewers MUST identify any unmet principle and require its resolution before acceptance.

Amendments MUST state the proposed wording, rationale and impact on existing guidance.
Project maintainers MUST approve amendments. On adoption, update the version and
amendment date, preserve the ratification date and reconcile affected guidance.

Use a MAJOR increment for incompatible changes, including removal or redefinition of
a principle, a MINOR increment for additions or material expansions, and a PATCH
increment for clarifications that leave obligations unchanged.

**Version**: 1.0.0 | **Ratified**: 2026-12-15 | **Last Amended**: 2026-12-15
