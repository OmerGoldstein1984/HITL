"""Human-in-the-loop: the gate (`gate`), the review queue (`queue`), and the event bus
(`events`). Import from the submodules; this package does not re-export, so importing
`triage_hitl.hitl.queue` (as `store.init_db` does) stays cheap and cycle-free."""
