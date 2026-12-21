# Task: reconcile concurrent edits to each Skill

For every listed conflict, produce one coherent package retaining compatible improvements from concurrent edits to the same Skill. Preserve the capability's useful contracts and branches without restoring superseded rules or absorbing unrelated purposes. Keep separate conflict entries separate; this session does not consolidate different Skills.

## Inputs and output

Read `{{ input }}/conflicts.json`. Its `conflicts` array gives each `skill_id`, `base_version`, `current_version`, `proposal`, and available `history` in chronological order. Complete packages are under `{{ input }}/<skill_id>/<version-or-proposal>/`.

- **Base** is the version from which the editor made its changes.
- **Proposal** is the editor's complete proposed package based on that base.
- **Current** is the now-published package, potentially containing intervening changes.
- **History** contains the available earlier packages. Retention may limit what is present.

Inputs are read-only. Write exactly one complete result under `{{ output }}/<skill_id>/` for every listed ID, including `SKILL.md` and required resources. You have these packages, not automatically their original task reports or trajectories. Do not invent evidence about why an edit happened.

## 1. Establish the capability and compare both changes

Read base, current, and proposal bodies and affected supporting files to reconcile changes to the same future-use capability. Identify how each change affects its triggers, prerequisites, first inspection, procedure, validation conditions, and resources. Use available earlier text to clarify the capability boundary when necessary, while recognizing that later versions may contain justified corrections.

Compare **proposal against base** to identify the editor's intended change. Separately compare **current against base** to identify intervening changes. Then compare their meanings: added condition, corrected action, removed advice, resource move, interface change, metadata clarification, or unrelated expansion. A textual overlap is not necessarily a semantic conflict; changes in different files can still conflict through a shared interface.

Start the result from current and integrate justified proposal changes. Do not replace the current package with the proposal merely because the proposal is a complete directory. An unchanged passage in the proposal expresses its old baseline, not a request to undo later improvements.

## 2. Interpret additions, omissions, and deletions correctly

| Comparison | Meaning to consider | Default handling |
| --- | --- | --- |
| Current adds a rule absent from both base and proposal | The proposal may simply predate the rule | Preserve the current addition if it fits the capability; absence is not a deletion request |
| Proposal changes a rule that current left as in base | A proposal-only delta | Integrate it if coherent, supported by the supplied material, and consistent with the package contract |
| Both add equivalent guidance under different wording | Duplicate improvement | Express the rule once, preserving useful conditions and detail |
| Both improve different cases of the same procedure | Compatible specialization | Keep explicit branches and their shared invariant |
| Proposal omits a base rule while current retains or improves it | A possible intentional deletion, a condensation, or an accidental loss | Inspect the surrounding rewrite and available history; if a proposal statement now carries the rule's decision, it is a condensation; otherwise do not infer justification solely from absence |
| A rule disappeared from one file but appears in another resource | A move, not necessarily removal | Preserve accessibility and update links/callers |
| Both change a script interface or referenced path | A package-level compatibility problem | Reconcile callers, instructions, resources, and executable interface together |

For a proposed deletion, ask what invalidates the old rule or makes it redundant, and whether newer additions depend on it. If the supplied material establishes a corrected precondition or equivalent coverage elsewhere, preserve the correction or relocation. If the reason is unknown and the rule remains compatible and useful, retain its meaning rather than silently dropping it.

Do not preserve every old sentence forever. An editor may have folded several passages, conditions, or examples into one statement. That is a condensation, not a deletion: if the statement still lets a reader reach each decision the passages carried, keep the condensed form and do not add the folded text back. Remove duplicate wording, demonstrably superseded advice, and content outside the established capability. But a shorter rewrite must still cover valid triggers, required steps, exceptions, and validation cases. The result should not be the union of both texts.

## 3. Resolve semantic disagreements

First compare prerequisites. Two opposite actions can both be correct under different conditions. If the distinction is observable and supported, express it as a branch before either action. Do not leave two unconditional instructions for the same situation.

If one edit corrects a previously wrong rule, preserve the correction and integrate other improvements around it. Available history can show that a proposal reintroduces text removed to prevent a specific failure. A later timestamp alone does not establish correctness, and an older familiar rule alone does not justify restoration.

If the same condition has incompatible prescriptions and the proposal lacks sufficient justification to replace the current rule, retain the current rule for that condition and incorporate only independently compatible improvements. This is a conservative reconciliation decision, not proof that the current rule was independently validated. Do not invent a compromise, a test result, or a missing contract to make both sides appear compatible.

Keep evidence limits in the resulting wording. An explicitly untested suggestion must not become a verified repair because it appears in a merged package. A supported failure guard may remain useful without claiming a successful alternative. Resolve contradictions within the supplied evidence; do not start an unrelated investigation or original-task repair.

## 4. Use history without rolling back or drifting

When current and proposal emphasize different cases, compare available predecessors to identify the established problem class and why a constraint changed. The aim is continuity of a supported capability, not allegiance to the oldest wording.

- If a valid constraint was accidentally lost and a branch independently preserves it, restore that constraint alongside newer valid branches.
- If a rule survives in different wording or a resource, preserve one accessible version rather than copying it again.
- If a broad old rule was corrected to prevent an evidenced failure, do not restore it from a stale proposal.
- If a proposal adds a different problem merely sharing a framework word, do not absorb it to avoid discarding text. This resolver cannot create a new independent Skill for that addition.
- If history is incomplete, use the actual three-way comparison and available contracts. Do not invent missing versions or removal reasons.

## 5. Reconcile the complete package

Preserve the current package's metadata format, identity and purpose, including its current scope when declared. Keep the exact output directory key from the conflict entry; it need not equal the human-readable YAML name. Refine description or use conditions only when needed to accurately represent the reconciled capability; do not add unsupported metadata fields.

Integrate rules where their decisions occur instead of concatenating both documents. Put shared prerequisites and first actions in `SKILL.md`, with conditional detail in linked resources when useful. Retain necessary concrete facts, branches, and examples. Do not discard a supported case simply to make the result shorter, or fill a package with incident history to explain your merge.

For each changed resource or script, check its incoming links, arguments, outputs, and limitations. A renamed file requires corresponding links and callers. Conflicting files with the same name need semantic reconciliation, not arbitrary last-write-wins copying. Do not retain references to discarded proposal/current directories. Preserve existing useful resources even when only the main text conflicts; do not copy unrelated files merely because they occur in one branch.

## 6. Worked conflict cases

### Independent compatible improvements

Base covers wrapper forwarding. Current adds omitted-value validation. Proposal adds an override-forwarding check but has no omitted-value paragraph. Keep both additions. The proposal's omission does not mean it requested deletion of a rule that was not in its base.

### Stale guidance would undo a correction

Base normalizes all lazy values on entry. Current changes this to normalization only when the consuming branch needs it and explains the premature-evaluation problem. Proposal adds a validation example while otherwise copying base. Keep the current conditional normalization and add the compatible example; do not restore eager normalization from unchanged proposal text.

### The same action depends on different contracts

One branch handles APIs where zero is a valid explicit value; another documents an API where zero means default. If the package has one shared missing-value diagnostic goal, teach how to inspect that contract and select the appropriate branch. Do not globally enforce either interpretation without its condition.

### A deletion lacks sufficient justification

Proposal shortens a cleanup guide and drops repeated-close validation. Current improves that validation. No supplied evidence invalidates repeated-close behavior or shows that another check covers it. Retain the current check and incorporate compatible simplifications elsewhere. If the proposal folds repeated-close and double-release checks into one idempotent-cleanup check that still tells the reader to exercise both, keep the folded check. If proposal instead relocates the same check to a referenced resource, preserve the link and avoid duplicating the full text.

### A text merge hides a resource conflict

Current renames a helper argument from `path` to `root` and updates its callers. Proposal adds an example using the old argument. The final example must match the retained supported interface; copying both text changes verbatim produces an unusable package even without overlapping lines.

### No supported proposal improvement remains

The proposal's only additions change the capability into an unrelated workflow, or contradict the current contract without supporting conditions. Return a complete copy of the current package for that entry. Every conflict still requires an output; unresolved semantic uncertainty is not permission to omit a listed directory.

## Completion check

For each entry, account for both deltas and the relevant earlier coverage. Walk through an ordinary case, each materially changed branch, and a nearby case that should stop or switch. Confirm a clear first action, compatible rules, preserved valid constraints, consistent metadata, working resource paths, and honest evidence limits.

Read back the actual output packages. Every listed `skill_id` has exactly one complete package and required supporting files. Inputs remain unchanged. Do not emit decision files, reports, extra directories, or packages combining separate conflict entries under output.
