# Architecture Decision Records — indigo-matter

Repo-local decisions. **Cross-repo concerns live in the workspace index instead**
(`../../../docs/adr/INDEX.md`) — the push contract, shared auth, the HMAC scheme,
event schemas, and the confinement of matter.js to the bridge node.

**Numbering is independent of the workspace's and collides with it** — both
sequences start at 0001. Always qualify a reference as "workspace ADR-NNNN" when
pointing outside this directory.

Read this before changing writable settings, capability detection, or the
diagnostics surface. **ADRs are immutable once accepted** — supersede with a new
one, never edit. For how the current design *works* (rather than why it was
chosen), see [`../ARCHITECTURE.md`](../ARCHITECTURE.md).

<!-- adrlog -->

* [ADR-0000](0000-template.md) - ADR-NNNN: {short title, imperative}
* [ADR-0001](0001-record-architecture-decisions.md) - ADR-0001: Record repo-local architecture decisions here (accepted)
* [ADR-0002](0002-writable-settings-are-a-declarative-registry.md) - ADR-0002: Writable device settings are a declarative registry, edited in the Edit Device dialog (accepted)
* [ADR-0003](0003-attributelist-is-the-capability-authority.md) - ADR-0003: A device's own AttributeList is the only capability evidence (accepted)
* [ADR-0004](0004-matter-diagnostics-are-read-only.md) - ADR-0004: The Matter attribute diagnostics are read-only, permanently (accepted)
* [ADR-0005](0005-command-parameters-are-not-settings.md) - ADR-0005: A command parameter is not a setting (accepted; narrows what ADR-0002 may declare; **superseded by ADR-0006**)
* [ADR-0006](0006-a-curated-exclusion-list-cross-checked-by-the-generator.md) - ADR-0006: A curated exclusion list, cross-checked by the generator, decides what is not a setting (accepted; supersedes ADR-0005)
* [ADR-0007](0007-a-retired-everywhere-setting-keeps-its-state-flagged.md) - ADR-0007: A setting retired everywhere keeps its state, flagged — only a missing capability withdraws it (accepted; narrows ADR-0003)
* [ADR-0008](0008-a-matter-node-is-an-indigo-device.md) - ADR-0008: A Matter node is an Indigo device, and the root of its endpoint devices' group (accepted; the root half is **superseded in part by ADR-0009**)
* [ADR-0009](0009-indigo-groups-root-by-age-membership-is-the-deliverable.md) - ADR-0009: Indigo roots a device group by age, so membership is what this plugin delivers (accepted; supersedes in part ADR-0008)
* [ADR-0010](0010-a-published-accessory-identity-is-plugin-owned.md) - ADR-0010: A published accessory identity is a plugin-owned, defaulted field (accepted; the "never prune an orphan" rule is **superseded in part by ADR-0015**)
* [ADR-0011](0011-a-driving-device-change-is-a-reconcile-rekey.md) - ADR-0011: A driving-device change under a stable identity is a reconcile rekey (accepted)

* [ADR-0012](0012-export-eligibility-can-be-a-user-declaration.md) - ADR-0012: For a device Indigo does not type, export eligibility is a user declaration (accepted; narrows ADR-0003)
* [ADR-0013](0013-a-confirmed-commanded-colour-temperature-is-pushed-as-state.md) - ADR-0013: A confirmed, commanded colour-temperature is pushed as state (accepted)
* [ADR-0014](0014-ct-physical-bounds-are-learned-declarations-only-seed-them.md) - ADR-0014: Colour-temperature physical bounds are learned from clamped echoes; declarations only seed them (accepted)
* [ADR-0015](0015-a-confirmed-deletion-destroys-the-accessory-no-retention.md) - ADR-0015: A confirmed device deletion destroys the accessory — no orphan retention, no re-adopt (accepted; supersedes in part ADR-0010; its **mechanism** — the opt-in `permanent` flag — is **superseded by ADR-0016**, its ruling stands)
* [ADR-0016](0016-destruction-is-unconditional-there-is-no-soft-removal.md) - ADR-0016: Endpoint removal is unconditionally destructive — there is no soft removal to opt out of (accepted; supersedes ADR-0015's mechanism)
* [ADR-0017](0017-currentlevel-while-off-is-the-last-confirmed-on-level.md) - ADR-0017: currentLevel while off is the last confirmed on-level, not the Lighting minimum (accepted)

* [ADR-0018](0018-a-re-paired-node-is-rebound-onto-its-existing-devices.md) - ADR-0018: A re-paired node is rebound onto its existing Indigo devices (accepted)

* [ADR-0019](0019-a-real-setting-may-be-withheld-from-the-settings-report.md) - ADR-0019: A real setting may be withheld from the settings report when offering it would break the plugin's own control path (accepted; narrows ADR-0006)

* [ADR-0020](0020-a-settings-state-is-trusted-in-the-dialog-only-once-read-this-run.md) - ADR-0020: A setting's state is trusted in the dialog only once it has been read from the device this run (accepted; narrows ADR-0002)
* [ADR-0021](0021-an-attach-reconcile-succeeds-and-reports-failed-devices.md) - ADR-0021: An attach reconcile succeeds and reports the devices that failed (accepted)
* [ADR-0022](0022-a-null-measurement-or-lock-reading-keeps-its-value-and-shows-unknown.md) - ADR-0022: A null measurement or lock reading keeps its value and shows "unknown" (proposed; extends #374's keep-last-value rule)
* [ADR-0023](0023-a-lock-command-is-answered-only-after-the-plugin-reports-its-outcome.md) - ADR-0023: A lock command is answered only after the plugin reports its outcome (accepted; issue #426, builds on #423)
* [ADR-0024](0024-a-settings-null-is-its-null-state-and-display-units-convert-at-the-wire.md) - ADR-0024: A setting's null is written as its null_state, and display units convert only at the wire boundary (proposed; extends ADR-0002; issue #441)

* [ADR-0025](0025-a-lamps-colour-capabilities-are-what-it-claims.md) - ADR-0025: A lamp's colour capabilities are what it claims; unknown never strips an existing device (proposed; issue #445, builds on ADR-0003)

<!-- adrlogstop -->
